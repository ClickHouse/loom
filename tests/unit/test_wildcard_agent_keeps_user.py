"""A read of one key under the wildcard agent `*` keeps a named user and session, as the
bulk read does (`get_many_by_keys`): '-' and '*' open the axis. ClickHouse, the Postgres
authority and the in-process store answer alike, and every op that reads one key under
`*` reads its source that way."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryGetInput, MemoryTouchInput, MemoryUnpinInput
from server.memory.api.models_lifecycle import (
    MemoryCopyToInput,
    MemoryEvidenceInput,
    MemoryPromoteInput,
    MemoryProvenanceInput,
)
from server.memory.api.models_temporal import MemoryOutcomeInput
from server.memory.app import copy_ops, evidence_reads, handlers, ops, promote
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.store import Identity, MemoryRow, history, pg_memory, reads
from server.operations.base import Role
from tests.unit.memory_store import MemoryStore

Read = Callable[[Identity], Awaitable[MemoryRow | None]]


@pytest.fixture
def table() -> MemoryStore:
    """Key `k` of o/A, written by alice and then by bob, under other agents and sessions."""
    store = MemoryStore()
    for version, (agent, user, session) in enumerate(
        [("a", "alice", "s1"), ("b", "bob", "s2")], start=1
    ):
        store.insert(
            "memory",
            [
                {
                    "org": "o",
                    "namespace": "A",
                    "agent": agent,
                    "user_id": user,
                    "session_id": session,
                    "memory_key": "k",
                    "memory_type": "semantic",
                    "value": f"{user}'s note",
                    "version": version,
                    "requires_review": 0,
                }
            ],
        )
    return store


class _CH:
    """loom.memory FINAL for a point read: the rows equal to every bound
    `column = {param:String}` of the statement, the newest version first."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def query_one(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
        binds = re.findall(r"(\w+) = \{(\w+):String\}", sql)
        hits = [r for r in self.store.final().values() if all(r[c] == params[p] for c, p in binds)]
        hit = max(hits, key=lambda r: int(r["version"]), default=None)
        return None if hit is None else {**hit, "value_text": hit["value"]}

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        hit = await self.query_one(sql, params)
        return [] if hit is None else [hit]


def _pg_fetchrow(store: MemoryStore) -> Callable[..., Awaitable[Any]]:
    """loom.memory_current for a head read: the heads equal to every bound `column = $n`,
    the newest version first, as the counted record `head_by_key` decodes."""

    async def fetchrow(sql: str, *args: Any) -> Any:
        binds = re.findall(r"(\w+) = \$(\d+)", sql)
        hits = [
            r for r in store.final().values() if all(r[c] == args[int(n) - 1] for c, n in binds)
        ]
        hit = max(hits, key=lambda r: int(r["version"]), default=None)
        if hit is None:
            return None
        return {
            **{col: hit.get(col, "") for col in TYPED_HEAD_FIELDS},
            "row": pg_memory.encode_row(hit),
            "folded_evidence": None,
            "folded_recall": None,
            "folded_recalled_at": None,
        }

    return fetchrow


def _reader(backend: str, store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> Read:
    monkeypatch.setattr(pg, "enabled", lambda: backend == "postgres")
    monkeypatch.setattr(pg, "fetchrow", _pg_fetchrow(store))
    if backend == "in_process":
        return lambda identity: store.get_by_key(identity, "k", scope=WHOLE_NAMESPACE)
    return lambda identity: reads.get_by_key(identity, "k", ch=_CH(store), scope=WHOLE_NAMESPACE)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["clickhouse", "postgres", "in_process"])
@pytest.mark.parametrize(
    ("user_id", "session_id", "holder"),
    [
        ("alice", "-", "alice"),
        ("-", "s1", "alice"),
        ("alice", "s1", "alice"),
        ("alice", "s2", None),
        # The defaults and '*' open the axes: the newest row of the key answers, as before.
        ("-", "-", "bob"),
        ("*", "*", "bob"),
    ],
)
async def test_a_wildcard_agent_read_keeps_a_named_user_and_session(
    monkeypatch: pytest.MonkeyPatch,
    table: MemoryStore,
    backend: str,
    user_id: str,
    session_id: str,
    holder: str | None,
) -> None:
    read = _reader(backend, table, monkeypatch)
    row = await read(
        Identity(org="o", namespace="A", agent="*", user_id=user_id, session_id=session_id)
    )
    assert (row.user_id if row is not None else None) == holder


_ALICE: dict[str, Any] = {"org": "o", "namespace": "A", "agent": "*", "user_id": "alice"}


class _Read(Exception):
    """The source row a handler read, raised to stop it there."""

    def __init__(self, row: MemoryRow | None) -> None:
        self.row = row


@pytest.fixture
def source_read(monkeypatch: pytest.MonkeyPatch, table: MemoryStore) -> Any:
    """`memory_repo.get_by_key` answered by the in-process store, raising the first row
    it reads; the caller is an admin of A and B. The read's identity alone picks the row,
    whatever scope the handler reads with."""

    async def _get(identity: Identity, memory_key: str, **_: Any) -> None:
        raise _Read(await table.get_by_key(identity, memory_key, scope=WHOLE_NAMESPACE))

    async def _plain(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(handlers, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.authz.may_be_restricted", _plain)
    set_current_auth(
        AuthInfo(
            subject="alice",
            org="o",
            namespaces=("A", "B"),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    yield
    set_current_auth(None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("source_read")
@pytest.mark.parametrize(
    "call",
    [
        lambda: handlers.handle_memory_get(
            MemoryGetInput(org="o", namespace="A", agent="*", user_id="alice", memory_key="k")
        ),
        lambda: copy_ops.handle_memory_copy_to(
            MemoryCopyToInput(
                from_org="o",
                from_namespace="A",
                memory_key="k",
                to_namespace="B",
                from_user_id="alice",
            )
        ),
        lambda: promote.handle_memory_promote(MemoryPromoteInput(**_ALICE, memory_key="k")),
        lambda: ops.handle_memory_outcome(
            MemoryOutcomeInput(**_ALICE, memory_key="k", outcome="positive")
        ),
        lambda: handlers.handle_memory_touch(
            MemoryTouchInput(**_ALICE, memory_key="k", ttl_seconds=60)
        ),
        lambda: handlers.handle_memory_unpin(MemoryUnpinInput(**_ALICE, memory_key="k")),
        lambda: evidence_reads.handle_memory_provenance(
            MemoryProvenanceInput(**_ALICE, memory_key="k")
        ),
    ],
    ids=[
        "memory.get",
        "memory.copy_to",
        "memory.promote",
        "memory.outcome",
        "memory.touch",
        "memory.unpin",
        "memory.provenance",
    ],
)
async def test_a_source_named_by_user_under_any_agent_is_that_users_row(
    call: Callable[[], Awaitable[Any]],
) -> None:
    """bob wrote the key after alice: a call naming alice under any agent reads hers."""
    with pytest.raises(_Read) as read:
        await call()
    assert read.value.row is not None and read.value.row.user_id == "alice"


@pytest.mark.asyncio
async def test_a_get_or_delete_under_another_agent_and_session_reaches_the_users_row(
    monkeypatch: pytest.MonkeyPatch, table: MemoryStore
) -> None:
    """A get, an unpin or a delete names a key, not the identity that wrote it: an
    exact-identity miss falls back to the caller's user under any agent and any session."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from tests.unit.memory_store import wire_memory_store

    wire_memory_store(monkeypatch, table)
    other = {"org": "o", "namespace": "A", "agent": "c", "user_id": "alice", "session_id": "s9"}
    row = await handlers.readable_version(MemoryGetInput(**other, memory_key="k"))
    assert row is not None and (row.agent, row.session_id) == ("a", "s1")
    unpinned = await handlers.handle_memory_unpin(MemoryUnpinInput(**other, memory_key="k"))
    assert unpinned.reason == "not_pinned"  # found, and not pinned
    out = await handlers.handle_memory_delete(MemoryDeleteInput(**other, memory_key="k"))
    assert out.tombstoned and table.head(memory_key="k", user_id="alice")["tombstoned_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "session_id", "holder"),
    [
        ("carol", "-", None),
        ("alice", "-", "alice"),
        ("-", "s1", "alice"),
        ("-", "-", "bob"),
        ("*", "*", "bob"),
    ],
)
async def test_the_evidence_fallback_under_any_agent_keeps_a_named_user_and_session(
    table: MemoryStore, user_id: str, session_id: str, holder: str | None
) -> None:
    """memory.evidence reads the key's head by key when its read under a wildcard misses:
    a user who holds no row of the key is answered no other user's."""
    asked = MemoryEvidenceInput(
        org="o", namespace="A", agent="*", user_id=user_id, session_id=session_id, memory_key="k"
    )
    hit = await evidence_reads._key_head(_CH(table), asked, WHOLE_NAMESPACE)
    assert (hit["user_id"] if hit is not None else None) == holder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "session_id", "bound"),
    [
        ("alice", "-", ["user_id = {u:String}"]),
        ("-", "s1", ["session_id = {s:String}"]),
        ("alice", "s1", ["user_id = {u:String}", "session_id = {s:String}"]),
        ("-", "-", []),
        ("*", "*", []),
    ],
)
async def test_a_history_under_any_agent_keeps_a_named_user_and_session(
    user_id: str, session_id: str, bound: list[str]
) -> None:
    """memory.history under `*` lists the revisions of the user and the session it names,
    the rows a read of the key at another time serves."""
    sent: list[str] = []

    class _Listing:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            sent.append(sql)
            return []

    wild = Identity(org="o", namespace="A", agent="*", user_id=user_id, session_id=session_id)
    await history.list_history(wild, "k", scope=WHOLE_NAMESPACE, ch=_Listing())
    (sql,) = sent
    assert [b for b in ("user_id = {u:String}", "session_id = {s:String}") if b in sql] == bound
