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
    DEFAULT_CHAR_LIMIT,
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
    """A namespace's own erasure, a list, an unknown scope and, for a write that names
    sessions, its sessions' erasures are listed for a write under its shadow; a finished,
    an abandoned, another namespace's, a user's, a speaker's and another org's are not, nor
    a session's for a write that names none."""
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
    listed = [("namespace", TARGET), ("namespace_list", '["a", "team"]'), ("a_newer_scope", "x")]
    params = stored_hold.ch_params(ORG, SHADOW, (THREAD,))
    rows = await ch.query_all(stored_hold.CH_OPEN, params=params)
    assert sorted((r["scope_type"], r["scope_value"]) for r in rows) == sorted(
        [*listed, ("session", _session())]
    )
    rows = await ch.query_all(stored_hold.CH_OPEN, params=stored_hold.ch_params(ORG, SHADOW))
    assert sorted((r["scope_type"], r["scope_value"]) for r in rows) == sorted(listed)


# Fails when a write that names no session reads the session erasures of its namespace:
# a full page of them would hold a document write no session scope reaches.
@needs_clickhouse
async def test_a_page_of_session_erasures_holds_no_write_that_names_no_session(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    sessions = [
        (str(i), ORG, "session", _session(session_id=f"t{i}"), "in_progress", 1)
        for i in range(1, stored_hold.ROWS + 1)
    ]
    await _erasures(ch, *sessions)
    rows = await ch.query_all(stored_hold.CH_OPEN, params=stored_hold.ch_params(ORG, SHADOW))
    assert rows == []
    stored_hold.refuse_held(rows, SHADOW, what="A document write")
    params = stored_hold.ch_params(ORG, SHADOW, ("t0",))
    rows = await ch.query_all(stored_hold.CH_OPEN, params=params)
    assert len(rows) == stored_hold.ROWS
    with pytest.raises(ErasureUnfinished) as full:
        stored_hold.refuse_held(rows, SHADOW, ("t0",), what="A conversation turn")
    assert full.value.whole_namespace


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
    [stored] = await ch.query_all("SELECT * FROM loom.documents")
    # Every field the write sent, the time read back as naive UTC.
    assert {k: stored[k] for k in row} == {**row, "ingested_at": datetime(2026, 1, 1)}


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


# Fails when a ClickHouse delete the hold refuses writes its removal record first: the
# outbox writes it before the tombstone, and replaying it would remove a block the call
# kept.
async def test_a_working_memory_delete_an_erasure_holds_records_no_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.store import governance_outbox
    from server.settings import settings

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "document_object_store", "s3")  # a journal store
    recorded: list[str] = []

    async def insert_ch(rows: list[dict[str, Any]], **_: Any) -> None:
        recorded.extend(r["kind"] for r in rows)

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
    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure"):
        await wm.handle_working_memory_delete(_block_input(WorkingMemoryDeleteInput))
    assert recorded == [] and ch.inserts == []
    assert [(r["target"], r["sessions"]) for r in ch.ledger] == [(TARGET, False)]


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
    assert table == "loom.working_memory"
    assert isinstance(row["created_at"], datetime) and row["version"] > 0
    assert row == {
        "org": ORG,
        "namespace": TARGET,
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "run_id": "r",
        "block_key": "notes",
        "content": "the plan",
        "char_limit": DEFAULT_CHAR_LIMIT,
        "created_at": row["created_at"],
        "updated_at": row["created_at"],
        "tombstoned_at": None,
        "version": row["version"],
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        "derived_from_run": "",
    }


# --- context offloads ----------------------------------------------------------------


def _offload(namespace: str = SHADOW) -> Any:
    from server.memory.api.models_context_offload import ContextOffloadInput

    return ContextOffloadInput(
        org=ORG, namespace=namespace, agent="a", content="the plan", summary="a plan"
    )


@pytest.mark.parametrize(
    ("scope_type", "scope_value"), [("namespace", TARGET), ("namespace_list", '["team"]')]
)
async def test_a_context_offload_waits_for_an_unfinished_erasure_of_its_target(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when an offload, whose row holds its text (`loom.context_blobs`), is written
    while an unfinished erasure of its namespace's target runs: it could land after the
    step that erases the table."""
    from server.memory.app import context_offload
    from server.memory.store import refusals

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _TurnCH([(scope_type, scope_value)])
    monkeypatch.setattr(refusals, "_default_client", lambda: ch)
    monkeypatch.setattr(context_offload, "get_client", lambda: ch)
    with pytest.raises(ErasureUnfinished, match="A context offload waits"):
        await context_offload.handle_context_offload(_offload())
    assert ch.inserts == [] and [p["target"] for p in ch.ledger] == [TARGET]


async def test_a_context_offload_beside_another_namespace_s_erasure_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import context_offload
    from server.memory.store import refusals

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _TurnCH([("namespace", "other"), ("user_id", "u1"), ("session", _session())])
    monkeypatch.setattr(refusals, "_default_client", lambda: ch)
    monkeypatch.setattr(context_offload, "get_client", lambda: ch)
    out = await context_offload.handle_context_offload(_offload())
    [(table, [row])] = ch.inserts
    assert table == "loom.context_blobs" and row["version"] > 0
    assert row == {
        "org": ORG,
        "namespace": SHADOW,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "blob_key": out.blob_key,
        "content": "the plan",
        "content_bytes": len(b"the plan"),
        "content_type": "text/plain",
        "summary": "a plan",
        "sha256": out.sha256,
        "created_at": row["created_at"],
        "expires_at": out.expires_at,
        "tombstoned_at": None,
        "version": row["version"],
    }


async def test_under_postgres_a_context_offload_reads_the_postgres_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import context_offload

    read: list[tuple[Any, ...]] = []
    written: list[Any] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == stored_hold.PG_OPEN
        read.append(args)
        return [{"scope_type": "namespace", "scope_value": TARGET}]

    async def offload(*args: Any, **kwargs: Any) -> None:
        written.append(kwargs)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(context_offload.offload_heads, "offload", offload)
    with pytest.raises(ErasureUnfinished):
        await context_offload.handle_context_offload(_offload())
    assert read == [(ORG, TARGET, stored_hold.ROWS, False)] and written == []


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
    assert (table, row) == (
        "loom.conversations",
        {
            "org": ORG,
            "namespace": SHADOW,
            "agent": "a",
            "thread_id": "t2",
            "msg_id": "m1",
            "role": "user",
            "content": "hello",
            "reasoning": "",
            "user_id": "-",
            "run_id": "-",
            "metadata": "{}",
            "tokens": 0,
            "is_saved": False,
            "saved_at": None,
            "writer": "",
        },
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
    assert read == [(ORG, TARGET, stored_hold.ROWS, True)]
    assert ch.inserts == [] and ch.ledger == []


# --- a save's head under the Postgres authority ---------------------------------------


class _ClaimConn:
    """The transaction of a save's claim: the upsert answers a claimed head, the ledger
    read lists `erasures`, no user erasure recorded the key."""

    def __init__(self, erasures: list[tuple[str, str]]) -> None:
        self.erasures = erasures
        self.statements: list[str] = []
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append(sql)
        self.executed.append((sql, args))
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
        self.executed.append((sql, args))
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
    # Read after the upsert, which holds the key's row lock, both under the namespace's
    # heads lock, which an erasure page takes exclusively.
    order = [
        conn.statements.index(sql)
        for sql in (
            pg_conversation_states._HEADS_SHARED,
            pg_conversation_states._CLAIM,
            stored_hold.PG_OPEN,
        )
    ]
    assert order == sorted(order)
    assert (pg_conversation_states._HEADS_SHARED, (ORG, SHADOW)) in conn.executed
    # The save names its thread: the read lists the namespace's session erasures too.
    assert (stored_hold.PG_OPEN, (ORG, TARGET, stored_hold.ROWS, True)) in conn.executed


class _PageConn:
    """An erasure step's dedicated connection: every statement in order, with its
    arguments; each page picks no head."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return ""

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.calls.append((sql, args))
        return 0


@pytest.mark.parametrize("scope", ["namespace", "session"])
async def test_an_erasure_page_of_heads_waits_for_the_saves_under_way(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """Fails when a namespace's or a session's page of conversation heads picks its heads
    without each namespace's heads lock: a page cannot see a head a save's open
    transaction inserted, so a first save that read the ledger before the erasure was
    recorded would land after the step. The lock is taken in sorted order, before the
    page's statement, in the page's transaction."""
    from types import SimpleNamespace

    from server.erasure.store import steps_pg

    conn = _PageConn()

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_PageConn]:
        yield conn

    async def fence_thread(conn: Any, org: str, kind: str, ns: str, thread: str) -> Any:
        return SimpleNamespace(leases=[], dropped=[])

    async def wait_out(leases: list[float]) -> None:
        return None

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg.jobs, "fence_thread", fence_thread)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    if scope == "namespace":
        await steps_pg.delete_pg_conversation_states_by_namespace(ORG, [SHADOW, TARGET])
    else:
        await steps_pg.delete_pg_conversation_states_by_session(ORG, TARGET, THREAD)
    lock = steps_pg._HEADS_EXCLUSIVE
    shapes = [("lock", args[1]) if sql == lock else ("page", args[2]) for sql, args in conn.calls]
    if scope == "namespace":
        assert shapes == [("lock", TARGET), ("page", TARGET), ("lock", SHADOW), ("page", SHADOW)]
    else:
        assert shapes == [("lock", TARGET), ("lock", SHADOW), ("page", [TARGET, SHADOW])]
    assert {args[0] for _, args in conn.calls} == {ORG}
