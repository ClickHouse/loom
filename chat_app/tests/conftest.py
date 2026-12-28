"""Fixtures: a turn store of each backend, the in-memory platform, a fake Loom, and a
config with consented delegation on a bot key, with a runner on it. Each config keeps its
session protection capsule in a directory of its own under the test's.

The Postgres cases need LOOM_CHAT_APP_TEST_DSN; each runs in a schema of its own, dropped
after the test. The embedded store's clock is the wall clock plus an offset a test moves.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import secrets
import socket
import sqlite3
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import loom
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fake_loom import RETURN_URL, FakeLoom
from loom_chat_app import metrics
from loom_chat_app.adapters.base import MessageRef, PlatformEvent
from loom_chat_app.adapters.testing import MemoryPlatform, message
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.delegation import DelegationState
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import State
from loom_chat_app.store.base import Store
from loom_chat_app.store.embedded import EmbeddedStore, iso
from loom_chat_app.store.postgres import PostgresStore

DSN = os.environ.get("LOOM_CHAT_APP_TEST_DSN", "")
needs_postgres = pytest.mark.skipif(not DSN, reason="LOOM_CHAT_APP_TEST_DSN is not set")
T0 = datetime(2026, 5, 4, 9, 0, tzinfo=UTC)
# A replica whose every readiness check passes.
READY = State(0.0, (), (), ("handbook",))
# A replica whose every readiness check passes, consented delegation included.
DELEGATING = dataclasses.replace(READY, delegation=DelegationState(True, ""))


class Clock:
    """A clock a test sets, for the code that reads seconds: `now`, 1000 unless given."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class ManualClock:
    """The wall clock plus an offset a test moves forward."""

    def __init__(self) -> None:
        self.offset = timedelta()

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)


def with_search_path(dsn: str, schema: str) -> str:
    return f"{dsn}{'&' if '?' in dsn else '?'}search_path={schema}"


@dataclass
class Backend:
    """A store and the test's handles on its rows and its time."""

    kind: str
    store: Store
    clock: ManualClock
    path: Path | None = None  # the embedded file
    dsn: str = ""  # the Postgres DSN, with the test's schema
    schema: str = ""
    tables: tuple[str, ...] = (
        "chat_turns",
        "chat_feedback_fallback",
        "chat_delegation",
        "chat_prompts",
        "chat_app_meta",
    )

    async def pg(self, sql: str, *args: Any) -> list[Any]:
        conn = await asyncpg.connect(self.dsn)
        try:
            return list(await conn.fetch(sql, *args))
        finally:
            await conn.close()

    def lite(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        db = sqlite3.connect(self.path or "", isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()

    async def lapse_leases(self) -> None:
        """Every running lease lapses now."""
        if self.kind == "postgres":
            await self.pg(
                "UPDATE chat_turns SET lease_until = now() - interval '1 second' "
                "WHERE state = 'running'"
            )
        else:
            self.clock.advance(301)  # past the longest lease

    async def make_due(self) -> None:
        """Every open turn's next attempt is due now."""
        if self.kind == "postgres":
            await self.pg(
                "UPDATE chat_turns SET next_attempt_at = now() "
                "WHERE state IN ('stored', 'admitted')"
            )
        else:
            self.clock.advance(61)  # past the longest backoff

    async def backdate(self, turn_ids: list[str], days: float) -> None:
        """Move the turns' creation back by `days`."""
        if self.kind == "postgres":
            await self.pg(
                "UPDATE chat_turns SET created_at = created_at - make_interval(days => $2) "
                "WHERE turn_id = ANY($1::text[])",
                turn_ids,
                days,
            )
            return
        for turn_id in turn_ids:
            when = self.clock() - timedelta(days=days)
            self.lite(
                "UPDATE chat_turns SET created_at = ? WHERE turn_id = ?", (iso(when), turn_id)
            )

    async def columns(self) -> dict[str, set[str]]:
        if self.kind == "postgres":
            rows = await self.pg(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = $1",
                self.schema,
            )
            found: dict[str, set[str]] = {}
            for row in rows:
                found.setdefault(row["table_name"], set()).add(row["column_name"])
            return found
        return {
            table: {row["name"] for row in self.lite(f"PRAGMA table_info({table})")}
            for table in self.tables
        }

    async def dump(self) -> str:
        """Every row of every table, as text."""
        if self.kind == "postgres":
            rows = [
                row[0]
                for table in self.tables
                for row in await self.pg(f"SELECT t::text FROM {table} t")
            ]
        else:
            rows = [
                str(tuple(row))
                for table in self.tables
                for row in self.lite(f"SELECT * FROM {table}")
            ]
        return "\n".join(rows)


@pytest.fixture(params=["embedded", pytest.param("postgres", marks=needs_postgres)])
async def backend(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Backend]:
    clock = ManualClock()
    if request.param == "embedded":
        path = tmp_path / "turns.db"
        store = EmbeddedStore(path, clock=clock)
        await store.open()
        yield Backend("embedded", store, clock, path=path)
        await store.close()
        return
    schema = f"t_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f"CREATE SCHEMA {schema}")
    dsn = with_search_path(DSN, schema)
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text(dsn)
    store = PostgresStore(dsn_file, pool_size=8)
    try:
        await store.open()
        yield Backend("postgres", store, clock, dsn=dsn, schema=schema)
        await store.close()
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


@pytest.fixture
def store(backend: Backend) -> Store:
    return backend.store


@pytest.fixture
def platform() -> MemoryPlatform:
    return MemoryPlatform()


@pytest.fixture
def fake_loom() -> Iterator[FakeLoom]:
    loom = FakeLoom().start()
    yield loom
    loom.gate.set()
    loom.stop()


@pytest.fixture
def make_config(tmp_path: Path, fake_loom: FakeLoom) -> Callable[..., ChatAppConfig]:
    token = tmp_path / "token"
    token.write_text("token-1")

    def make(
        *,
        ui: dict[str, Any] | None = None,
        identity: dict[str, Any] | None = None,
        limits: dict[str, Any] | None = None,
        audience: dict[str, Any] | None = None,
        loom: dict[str, Any] | None = None,
        threads: dict[str, Any] | None = None,
        charts: dict[str, Any] | None = None,
        feedback: dict[str, Any] | None = None,
        **store: Any,
    ) -> ChatAppConfig:
        return ChatAppConfig.model_validate(
            {
                "loom": {
                    "url": fake_loom.url,
                    "org": "acme",
                    "namespace": "handbook",
                    "token_file": str(token),
                    "session_protection_dir": str(tmp_path / "session-protection"),
                    **(loom or {}),
                },
                "platform": {"adapter": "testing"},
                "store": {"embedded_file": str(tmp_path / "turns.db"), **store},
                "identity": {"email_domains": ["example.com"], **(identity or {})},
                "limits": limits or {},
                "ui": ui or {},
                "readiness": {"status_file": str(tmp_path / "ready.json")},
                "audience": audience or {},
                "threads": threads or {},
                "charts": charts or {},
                "feedback": feedback or {},
            }
        )

    return make


@pytest.fixture
def delegation_config(tmp_path: Path, fake_loom: FakeLoom) -> ChatAppConfig:
    """A config on a bot key with consented delegation, its key files under tmp_path."""
    key = ec.generate_private_key(ec.SECP256R1())
    key_file = tmp_path / "bot.pem"
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    state_key = tmp_path / "state-key"
    state_key.write_text(secrets.token_urlsafe(48))
    return ChatAppConfig.model_validate(
        {
            "loom": {
                "url": fake_loom.url,
                "org": "acme",
                "namespace": "handbook",
                "client_id": "chat-bot",
                "key_file": str(key_file),
                "session_protection_dir": str(tmp_path / "session-protection-bot"),
            },
            "platform": {"adapter": "testing"},
            "store": {"embedded_file": str(tmp_path / "turns.db")},
            "identity": {"email_domains": ["example.com"]},
            "readiness": {"status_file": str(tmp_path / "ready.json")},
            "delegation": {
                "enabled": True,
                "return_url": RETURN_URL,
                "state_key_file": str(state_key),
            },
        }
    )


@pytest.fixture
async def bot(delegation_config: ChatAppConfig) -> AsyncIterator[loom.Agent]:
    """The agent on the bot's login, which redeems codes at the fake Loom."""
    client = LoomClient(delegation_config)
    yield client.bot_agent
    await client.close()


@pytest.fixture
async def delegating(delegation_config: ChatAppConfig) -> AsyncIterator[LoomClient]:
    """The Loom client on the bot's key, which exchanges a person's grant."""
    client = LoomClient(delegation_config)
    yield client
    await client.close()


@pytest.fixture
def make_delegating(
    backend: Backend,
    platform: MemoryPlatform,
    delegating: LoomClient,
    delegation_config: ChatAppConfig,
) -> Callable[..., Runner]:
    def make(
        holder: str = "replica-a",
        *,
        state: State = DELEGATING,
        clock: Callable[[], datetime] = lambda: T0,
    ) -> Runner:
        """A runner with consented delegation on, on the bot's key, whose readiness finds
        delegation ready unless `state` says otherwise; its clock reads `T0` unless given."""
        return Runner(
            delegation_config,
            backend.store,
            platform,
            delegating,
            lambda: state,
            holder=holder,
            clock=clock,
            monotonic=lambda: clock().timestamp(),
        )

    return make


@pytest.fixture
def loom_seconds() -> Clock:
    """The Loom client's monotonic clock, which a test moves."""
    return Clock()


@pytest.fixture
async def loom_client(
    make_config: Callable[..., ChatAppConfig], loom_seconds: Clock
) -> AsyncIterator[LoomClient]:
    client = LoomClient(make_config(), monotonic=loom_seconds)
    yield client
    await client.close()


@pytest.fixture
def make_runner(
    backend: Backend,
    platform: MemoryPlatform,
    loom_client: LoomClient,
    make_config: Callable[..., ChatAppConfig],
) -> Callable[..., Runner]:
    def make(
        holder: str = "replica-a",
        ui: dict[str, Any] | None = None,
        identity: dict[str, Any] | None = None,
        limits: dict[str, Any] | None = None,
        readiness: Callable[[], State] = lambda: READY,
        audience: dict[str, Any] | None = None,
        loom: dict[str, Any] | None = None,
        clock: Callable[[], datetime] = lambda: T0,
        threads: dict[str, Any] | None = None,
        charts: dict[str, Any] | None = None,
        feedback: dict[str, Any] | None = None,
        **store: Any,
    ) -> Runner:
        """A runner on the test's store, platform and fake Loom; its clock reads `T0`,
        before any question a test asks, so no answer is late unless a test says."""
        cfg = make_config(
            ui=ui,
            identity=identity,
            limits=limits,
            audience=audience,
            loom=loom,
            threads=threads,
            charts=charts,
            feedback=feedback,
            **store,
        )
        return Runner(
            cfg,
            backend.store,
            platform,
            loom_client,
            readiness,
            holder=holder,
            clock=clock,
            # The test's clock ends kept views too, so moving it moves both.
            monotonic=lambda: clock().timestamp(),
        )

    return make


@pytest.fixture
def turn_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The `loom.chat_app.turns` events counted during the test."""
    seen: list[str] = []

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen.extend([attributes["event"]] * amount)

    monkeypatch.setattr(metrics, "TURNS", Recorder())
    return seen


def ask(
    platform: MemoryPlatform,
    key: str,
    *,
    text: str = "When are deploys frozen?",
    requester: str = "member-1",
    conversation: str = "channel-1",
    thread_key: str | None = None,
    kind: str = "direct",
    posted_at: datetime = T0,
) -> PlatformEvent:
    """A question posted on the platform, and the event that delivers it."""
    ref = MessageRef(conversation, key)
    platform.messages[ref] = message(ref, requester, text, posted_at)
    if thread_key and thread_key != key:
        platform.thread_of[ref] = thread_key
    return PlatformEvent(
        kind,  # type: ignore[arg-type]
        platform.name,
        "workspace-1",
        conversation,
        key,
        key if thread_key is None else thread_key,
        requester,
        posted_at,
        False,
        "",
        f"tag-{key}",
    )


def rotate(token_file: Path, bearer: str) -> None:
    """Replace the token file in one step, as a renewing process does."""
    fresh = token_file.with_suffix(".new")
    fresh.write_text(bearer + "\n")
    os.replace(fresh, token_file)


def free_port() -> int:
    """A local TCP port no socket holds now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def eventually(check: Callable[[], Awaitable[bool] | bool], within_s: float = 10.0) -> None:
    """Wait until `check` holds, polling; fail after `within_s` seconds."""
    deadline = asyncio.get_running_loop().time() + within_s
    while True:
        result = check()
        if isinstance(result, Awaitable):
            result = await result
        if result:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the condition did not hold in time")
        await asyncio.sleep(0.02)
