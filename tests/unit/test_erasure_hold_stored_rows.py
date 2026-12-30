"""A write that stores rows an unfinished erasure may reach waits for it
(`server.erasure.domain.stored_hold`): a document's row, a working-memory block, and a
conversation turn, its vector and its save, under ClickHouse alone and under the Postgres
authority.

A namespace erasure erases the namespace's derived shadow with it, so a write stored there
is judged by its target. Fails when a write admitted while the erasure is unfinished is
stored: it could land after the step that erases its table and outlive the completed
erasure. The ClickHouse ledger read runs on clickhouse-local; the Postgres reads and the
writes around them run on fakes that answer the read as its statement would.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.errors import ErasureUnfinished
from server.erasure.domain import stored_hold
from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.store import conversations, documents, pg_conversation_states
from server.knowledge.store.conversations import MessageInsert
from server.memory.api.models_working_memory import (
    WorkingMemoryDeleteInput,
    WorkingMemorySetInput,
)
from server.memory.app import working_memory as wm
from server.memory.domain.labels import LabelSet
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.erasure_hold
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG = "o"
TARGET = "team"
SHADOW = "team~derived"
THREAD = "t1"
UNLABELLED = LabelSet((), (), "person", "person")


def _session(namespace: str = TARGET, session_id: str = THREAD) -> str:
    return json.dumps({"namespace": namespace, "session_id": session_id})


# --- the judge ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "namespace", "sessions", "held"),
    [
        ("namespace", TARGET, TARGET, (), True),
        ("namespace", TARGET, SHADOW, (), True),
        ("namespace", TARGET, "other", (), False),
        ("namespace_list", json.dumps(["a", TARGET]), SHADOW, (), True),
        ("namespace_list", json.dumps(["a"]), TARGET, (), False),
        ("namespace_list", "not a list", TARGET, (), True),
        ("a_newer_scope", "x", TARGET, (), True),
        ("user_id", "u1", TARGET, (), False),
        ("speaker", "{}", TARGET, (), False),
        ("session", _session(), SHADOW, (THREAD,), True),
        ("session", _session(), TARGET, ("t2",), False),
        ("session", _session(), TARGET, (), False),
        ("session", "not a scope", TARGET, (), True),
    ],
)
def test_an_erasure_holds_a_write_stored_under_its_target_or_the_target_s_shadow(
    scope_type: str, scope_value: str, namespace: str, sessions: tuple[str, ...], held: bool
) -> None:
    assert stored_hold.may_cover_stored(scope_type, scope_value, namespace, sessions) is held


def test_a_full_page_holds_the_whole_namespace_and_session_scopes_hold_their_sessions() -> None:
    other = [{"scope_type": "namespace_list", "scope_value": '["a"]'}] * stored_hold.ROWS
    with pytest.raises(ErasureUnfinished) as full:
        stored_hold.refuse_held(other, TARGET, what="A write")
    assert full.value.whole_namespace
    session = [{"scope_type": "session", "scope_value": _session()}]
    stored_hold.refuse_held(session, TARGET, ("t2",), what="A write")
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure") as one:
        stored_hold.refuse_held(session, SHADOW, (THREAD,), what="A write")
    assert not one.value.whole_namespace


# --- the ClickHouse ledger read -------------------------------------------------------


async def _erasures(ch: KeptCH, *rows: tuple[str, str, str, str, str, int]) -> None:
    """Ledger rows (id, org, scope_type, scope_value, status, version), each with the
    failure reason its status implies: an abandoned one names the recovery worker's."""
    for i, (sid, org, scope_type, value, status, version) in enumerate(rows):
        reason = f"{ABANDONED_REASON_PREFIX}5)" if status == "abandoned" else ""
        await ch.execute(
            "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester,"
            " status, failure_reason, version) VALUES (toUUID({id:String}), {org:String},"
            " {t:String}, {v:String}, 'r', {s:String}, {why:String}, {ver:UInt64})",
            {
                "id": f"00000000-0000-4000-8000-{int(sid):012d}",
                "org": org,
                "t": scope_type,
                "v": value,
                "s": "failed" if status == "abandoned" else status,
                "why": reason,
                "ver": version + i,
            },
        )


@needs_clickhouse
async def test_the_clickhouse_read_lists_what_may_reach_the_target_and_nothing_finished(
    tmp_path: Path,
) -> None:
    """A namespace's own erasure, a list, an unknown scope and its sessions' erasures are
    listed for a write under its shadow; a finished, an abandoned, another namespace's, a
    user's, a speaker's and another org's are not."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    await _erasures(
        ch,
        ("1", ORG, "namespace", TARGET, "in_progress", 1),
        ("2", ORG, "namespace_list", '["a", "team"]', "queued", 1),
        ("3", ORG, "a_newer_scope", "x", "failed", 1),
        ("4", ORG, "session", _session(), "in_progress", 1),
        ("5", ORG, "namespace", "other", "in_progress", 1),
        ("6", ORG, "session", _session("other"), "in_progress", 1),
        ("7", ORG, "user_id", "u1", "in_progress", 1),
        ("8", ORG, "speaker", "{}", "in_progress", 1),
        ("9", "another-org", "namespace", TARGET, "in_progress", 1),
        ("10", ORG, "namespace", TARGET, "abandoned", 1),
        ("11", ORG, "namespace", TARGET, "in_progress", 1),
        ("11", ORG, "namespace", TARGET, "completed", 2),
    )
    rows = await ch.query_all(stored_hold.CH_OPEN, params=stored_hold.ch_params(ORG, SHADOW))
    assert sorted((r["scope_type"], r["scope_value"]) for r in rows) == sorted(
        [
            ("namespace", TARGET),
            ("namespace_list", '["a", "team"]'),
            ("a_newer_scope", "x"),
            ("session", _session()),
        ]
    )


# --- documents ------------------------------------------------------------------------


def _doc_row(namespace: str) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": "doc://made-up/plan.md",
        "doc_id": "11111111-2222-4333-8444-555555555555",
        "title": "Plan",
        "content": "The plan.",
        "tags": [],
        "metadata": "{}",
        "version": 7,
        "superseded_at": None,
        "ingested_at": datetime(2026, 1, 1, tzinfo=UTC),
        "content_sha256": "c" * 64,
    }


def _admitting(row: dict[str, Any]) -> DocumentAdmission:
    """The suites' read naming the row's text, which a shadow's row takes from its target."""
    return DocumentAdmission(ORG, TARGET, frozenset({(row["source_uri"], row["content_sha256"])}))


@needs_clickhouse
@pytest.mark.parametrize("namespace", [TARGET, SHADOW])
@pytest.mark.parametrize(
    ("scope_type", "scope_value"),
    [("namespace", TARGET), ("namespace_list", '["team"]')],
)
async def test_a_document_waits_for_an_unfinished_erasure_of_its_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    scope_type: str,
    scope_value: str,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = KeptCH(tmp_path, ddl("erasure_requests"), ddl("documents"))
    await _erasures(ch, ("1", ORG, scope_type, scope_value, "in_progress", 1))
    row: Any = _doc_row(namespace)
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure"):
        await documents.insert_many([row], admission=_admitting(row), over={}, ch=ch)  # type: ignore[arg-type]
    assert await ch.query_all("SELECT count() AS n FROM loom.documents") == [{"n": 0}]


@needs_clickhouse
async def test_a_document_of_another_namespace_or_beside_a_session_erasure_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = KeptCH(tmp_path, ddl("erasure_requests"), ddl("documents"))
    await _erasures(
        ch,
        ("1", ORG, "namespace", "other", "in_progress", 1),
        ("2", ORG, "session", _session(), "in_progress", 1),
        ("3", ORG, "user_id", "u1", "in_progress", 1),
    )
    row: Any = _doc_row(SHADOW)
    assert await documents.insert_many([row], admission=_admitting(row), over={}, ch=ch) == 1  # type: ignore[arg-type]
    stored = await ch.query_all(
        "SELECT namespace, source_uri, version, content FROM loom.documents"
    )
    assert stored == [
        {"namespace": SHADOW, "source_uri": row["source_uri"], "version": 7, "content": "The plan."}
    ]


# --- working memory on ClickHouse -----------------------------------------------------


class _BlockCH:
    """A ClickHouse client whose ledger read lists `erasures`, whose read of the block's
    rows answers `block`, and which records every insert."""

    def __init__(self, erasures: list[tuple[str, str]], block: list[dict[str, Any]] | None = None):
        self.erasures, self.block = erasures, block or []
        self.ledger: list[dict[str, Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "loom.erasure_requests" in sql:
            assert sql == stored_hold.CH_OPEN
            self.ledger.append(dict(params or {}))
            return [{"scope_type": t, "scope_value": v} for t, v in self.erasures]
        if "{names:Array(String)}" in sql:
            return [dict(r) for r in self.block]
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))


def _block_input(model: Any, **fields: Any) -> Any:
    identity = {"org": ORG, "namespace": TARGET, "agent": "a", "user_id": "u"}
    return model(**identity, session_id="s", run_id="r", block_key="notes", **fields)


@pytest.mark.parametrize(
    ("scope_type", "scope_value"),
    [("namespace", TARGET), ("namespace_list", '["team"]'), ("a_newer_scope", "x")],
)
async def test_a_working_memory_write_waits_for_an_unfinished_erasure_of_its_target(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _BlockCH([(scope_type, scope_value)])
    monkeypatch.setattr(wm, "get_client", lambda: ch)
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure"):
        await wm.handle_working_memory_set(
            _block_input(WorkingMemorySetInput, content="the plan"), label=UNLABELLED
        )
    assert ch.inserts == []
    assert ch.ledger and ch.ledger[0]["target"] == TARGET


async def test_a_working_memory_delete_writes_no_tombstone_while_an_erasure_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ClickHouse delete stores a tombstone that copies the block's row, text included."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    head = {
        "namespace": TARGET,
        "block_key": "notes",
        "content": "the plan",
        "char_limit": 64,
        "version": 1,
        "updated_at": datetime(2026, 1, 1),
        "tombstoned_at": None,
    }
    ch = _BlockCH([("namespace", TARGET)], [head])
    monkeypatch.setattr(wm, "get_client", lambda: ch)
    with pytest.raises(ErasureUnfinished):
        await wm.handle_working_memory_delete(_block_input(WorkingMemoryDeleteInput))
    assert ch.inserts == []


async def test_a_working_memory_write_beside_a_user_or_session_erasure_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _BlockCH([("user_id", "u"), ("session", _session(session_id="s"))])
    monkeypatch.setattr(wm, "get_client", lambda: ch)
    await wm.handle_working_memory_set(
        _block_input(WorkingMemorySetInput, content="the plan"), label=UNLABELLED
    )
    [(table, [row])] = ch.inserts
    assert (table, row["namespace"], row["block_key"], row["content"]) == (
        "loom.working_memory",
        TARGET,
        "notes",
        "the plan",
    )


# --- conversation turns and vectors ---------------------------------------------------


class _TurnCH:
    """A ClickHouse client whose ledger read lists `erasures` and which records inserts."""

    def __init__(self, erasures: list[tuple[str, str]]) -> None:
        self.erasures = erasures
        self.ledger: list[dict[str, Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        assert sql == stored_hold.CH_OPEN, sql
        self.ledger.append(dict(params or {}))
        return [{"scope_type": t, "scope_value": v} for t, v in self.erasures]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))


def _turn(namespace: str = TARGET, thread_id: str = THREAD) -> MessageInsert:
    return MessageInsert(
        org=ORG,
        namespace=namespace,
        agent="a",
        thread_id=thread_id,
        msg_id="m1",
        role="user",
        content="hello",
    )


def _vector(namespace: str = TARGET, thread_id: str = THREAD) -> Any:
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": "a",
        "thread_id": thread_id,
        "msg_id": "m1",
        "role": "user",
        "content_excerpt": "hello",
        "embedding_model": "m",
        "embedding_dim": 0,
        "embedding": [],
        "user_id": "-",
        "run_id": "-",
        "embed_attempts": 1,
        "embed_last_error": "",
        "embed_failed_at": None,
        "is_saved": False,
        "saved_at": None,
        "ts": datetime(2026, 1, 1),
        "writer": "",
    }


@pytest.mark.parametrize("namespace", [TARGET, SHADOW])
@pytest.mark.parametrize(
    ("scope_type", "scope_value"),
    [("namespace", TARGET), ("namespace_list", '["team"]'), ("session", _session())],
)
async def test_a_turn_and_its_vector_wait_for_an_unfinished_erasure_that_reaches_them(
    monkeypatch: pytest.MonkeyPatch, namespace: str, scope_type: str, scope_value: str
) -> None:
    """`conversation.append`, its import and `save_message` store their turns through
    `append`, and every vector goes through `insert_embedding`."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _TurnCH([(scope_type, scope_value)])
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure"):
        await conversations.append(_turn(namespace), once_per_identity=True, ch=ch)  # type: ignore[arg-type]
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure"):
        await conversations.insert_embedding(_vector(namespace), ch=ch)  # type: ignore[arg-type]
    assert ch.inserts == []
    assert [p["target"] for p in ch.ledger] == [TARGET, TARGET]


async def test_a_turn_of_another_thread_or_namespace_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _TurnCH([("session", _session()), ("namespace", "other"), ("user_id", "u1")])
    await conversations.append(_turn(SHADOW, thread_id="t2"), ch=ch)  # type: ignore[arg-type]
    [(table, [row])] = ch.inserts
    assert (table, row["namespace"], row["thread_id"], row["content"]) == (
        "loom.conversations",
        SHADOW,
        "t2",
        "hello",
    )


async def test_under_postgres_a_turn_reads_the_postgres_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turns are ClickHouse rows under either authority; the erasure's ledger is
    Postgres's under its authority."""
    read: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == stored_hold.PG_OPEN
        read.append(args)
        return [{"scope_type": "namespace", "scope_value": TARGET}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _TurnCH([])
    with pytest.raises(ErasureUnfinished):
        await conversations.append(_turn(SHADOW), ch=ch)  # type: ignore[arg-type]
    assert read == [(ORG, TARGET, stored_hold.ROWS)]
    assert ch.inserts == [] and ch.ledger == []


# --- a save's head under the Postgres authority ---------------------------------------


class _ClaimConn:
    """The transaction of a save's claim: the upsert answers a claimed head, the ledger
    read lists `erasures`, no user erasure recorded the key."""

    def __init__(self, erasures: list[tuple[str, str]]) -> None:
        self.erasures = erasures
        self.statements: list[str] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append(sql)
        return ""

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        self.statements.append(sql)
        org, namespace, thread_id, agent, msg_id, user_id, at, ts = args
        return {
            "org": org,
            "namespace": namespace,
            "thread_id": thread_id,
            "agent": agent,
            "msg_id": msg_id,
            "user_id": user_id,
            "is_saved": True,
            "saved_at": at,
            "tombstoned_at": None,
            "summary_msg_id": "",
            "released": False,
            "released_by": None,
            "released_ts": None,
            "ts": ts,
            "version": 1,
        }

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.statements.append(sql)
        assert sql == stored_hold.PG_OPEN
        return [{"scope_type": t, "scope_value": v} for t, v in self.erasures]

    async def fetchval(self, sql: str, *args: Any) -> bool:
        self.statements.append(sql)
        return False


@pytest.mark.parametrize(
    ("scope_type", "scope_value"), [("namespace", TARGET), ("session", _session())]
)
async def test_a_save_s_claim_waits_for_an_unfinished_erasure_that_reaches_its_turn(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    conn = _ClaimConn([(scope_type, scope_value)])
    published: list[Any] = []

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_ClaimConn]:
        yield conn

    async def not_tombstoned(*_: Any) -> bool:
        return False

    async def publish(conn: Any, org: str, namespace: str, heads: Any, **_: Any) -> list[Any]:
        published.extend(heads)
        return ["job"]

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg_conversation_states, "tombstoned", not_tombstoned)
    monkeypatch.setattr(pg_conversation_states, "publish", publish)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure"):
        await pg_conversation_states.claim_saved(
            ORG, SHADOW, (THREAD, "a", "m1"), ts=at, user_id="u", at=at
        )
    assert published == []
    # Read after the upsert, which holds the key's row lock.
    assert conn.statements.index(stored_hold.PG_OPEN) > conn.statements.index(
        pg_conversation_states._CLAIM
    )
