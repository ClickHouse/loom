"""Under the Postgres authority a knowledge document's text and a replay answer are sealed
(storage-authority.md, "Content keys"): their writers store them sealed under keys Postgres
made, a source's content key and an org's answer key, every reader opens them and refuses a
row stored plain, their erasures delete their keys, and the boot seals the rows stored plain
once and leaves no page holding their text."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest
from cryptography.exceptions import InvalidTag

from server import boot
from server.core import content_keys, idempotency, pg, write_deadline
from server.core.errors import RequestDeadlineError
from server.core.seal import SEALED, unseal_content
from server.erasure.store import key_tables, mutations, pg_ledger, steps_pg
from server.knowledge.app import pg_delivery
from server.knowledge.domain import document_heads
from server.knowledge.domain.sealed_documents import CONTENT_BYTES, name_key_id, source_key_ref
from server.knowledge.store import document_text, pg_documents, source_documents
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration.test_pg_content_keys import _pages_holding
from tests.integration.test_pg_content_keys import admin as admin  # the fixture

pytestmark = pytest.mark.asyncio

CREATED = datetime(2026, 1, 2, 3, 4, 5)
SHA = "c" * 64
# Text Postgres cannot store (a NUL) is kept in base64 (`pg_documents.keep_text`).
ODD = "the text of b\x00 with é" * 20
ANSWER = {"memory_id": "m", "value": "the answer's value"}
# Loom's own, which the `conn` fixture replaces with sessions on its connection.
_TRANSACTION, _DEDICATED = pg.transaction, pg.dedicated


@pytest.fixture
async def dsn() -> AsyncIterator[str]:
    """A database its role owns, which is no superuser, as on a managed service."""
    async with own_database(owner=True) as d:
        yield d


@pytest.fixture
async def conn(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    c = await asyncpg.connect(dsn)

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        async with c.transaction():
            yield c

    @contextlib.asynccontextmanager
    async def session(*_args: Any, **_kw: Any) -> AsyncIterator[Any]:
        yield c

    async def no_documents(*_args: Any) -> AsyncIterator[list[tuple[str, str]]]:
        for page in ():
            yield page

    try:
        await pg.init_connection(c)
        monkeypatch.setattr(pg, "enabled", lambda: True)
        for name in ("fetch", "fetchrow", "fetchval", "execute"):
            monkeypatch.setattr(pg, name, getattr(c, name))
        monkeypatch.setattr(pg, "transaction", transaction)
        monkeypatch.setattr(pg, "dedicated", session)
        monkeypatch.setattr(pg, "migration_session", session)
        monkeypatch.setattr(steps_pg, "documents_in_clickhouse", no_documents)
        await _document(c, "n", "kb://a", "u1", content="the text of a")
        await _document(c, "n", "kb://b", "u2", content=ODD)
        await _document(c, "copy", "kb://a", "u1", content="the text of a")
        await c.execute(
            "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, "
            "state, status_code, response_body, response_headers, expires_at) VALUES ('o', "
            "'plain', 's', 'memory.set', 'd', 'done', 200, $1, '{}', now() + interval '1 day')",
            ANSWER,
        )
        yield c
    finally:
        await c.close()


def _row(namespace: str, uri: str, user_id: str, *, content: str, version: int) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": namespace,
        "source_uri": uri,
        "doc_id": str(uuid.uuid4()),
        "title": f"title of {uri}",
        "content": content,
        "description": f"said of {uri}",
        "tags": ["t"],
        "metadata": json.dumps({"source_revision": "r1"}),
        "version": version,
        "revision": 1,
        "superseded_at": None,
        "ingested_at": CREATED,
        "content_sha256": SHA,
        "user_id": user_id,
        "actor": "user:a",
        "hidden_json": "",
        "hidden_visible": [],
        "access_json": "",
    }


async def _document(
    conn: Any, namespace: str, uri: str, user_id: str, *, content: str, version: int = 3
) -> None:
    """A head and its delivery, due, stored plain as a build before content keys stored
    them."""
    row = pg_documents.encode_row(_row(namespace, uri, user_id, content=content, version=version))
    await conn.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
        "deleted, user_id, row) VALUES ('o', $1, $2, $3, 1, false, $4, $5)",
        namespace,
        uri,
        version,
        user_id,
        row,
    )
    await _delivery(conn, namespace, uri, user_id, row, version)


async def _delivery(
    conn: Any, namespace: str, uri: str, user_id: str, row: dict[str, Any], version: int
) -> None:
    await conn.execute(
        "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version, user_id, "
        "row, targets, lease_until) VALUES ('o', $1, $2, $3, $4, $5, 1, now() - interval '1 s')",
        namespace,
        uri,
        version,
        user_id,
        row,
    )


async def _seal(conn: Any) -> int:
    """The boot's seal, which finds every row stored plain: it seals each delivery and
    keeps each head without its text."""
    sealed = await content_keys.seal_at_boot(boot.sealed_tables())
    assert not await _heads_hold_text(conn)
    plain = await conn.fetchval(
        "SELECT count(*) FROM loom.knowledge_deliveries "
        f"WHERE NOT row ? '{SEALED}' OR row ? 'content'"
    )
    assert plain == 0
    return sealed


async def _heads_hold_text(conn: Any) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT bool_or(row ?| $1::text[]) FROM loom.knowledge_heads",
            list(document_heads.TEXT_KEYS),
        )
    )


def _text_at(namespace: str, *uris: str, columns: tuple[str, ...] = ("content",)) -> Any:
    """The text of these sources at version 3, read as owed: from their deliveries."""
    at = {u: (3, True) for u in uris}
    return document_text.text_at("o", namespace, at, columns=columns)


async def _claimed(conn: Any) -> list[tuple[str, str, dict[str, Any]]]:
    claimed, _ = await pg_documents.claim_due(10, refused=[])
    # Due again, for the read after the seal.
    await conn.execute(
        "UPDATE loom.knowledge_deliveries SET lease_until = now() - interval '1 s' "
        "WHERE lease_until <> 'infinity'"
    )
    return sorted((c.namespace, c.source_uri, c.document()) for c in claimed)


async def _replayed(key: str) -> Any:
    owner = idempotency.Scope(key=key, org="o", subject="s")
    got = await idempotency.check_owned(owner, "memory.set", "d")
    assert got.hit is not None
    return got.hit.body


_TEXT = ("content", "description", "hidden_json", "hidden_visible")
_READERS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "heads": lambda c: pg_documents.heads("o", "n", ["kb://a", "kb://b"]),
    "text_at": lambda c: _text_at("n", "kb://a", "kb://b", columns=_TEXT),
    "heads of plain columns": lambda c: pg_documents.heads(
        "o", "n", ["kb://a", "kb://b"], columns=("title", "tags", "access_json")
    ),
    "text_at of the description": lambda c: _text_at(
        "n", "kb://a", "kb://b", columns=("description", "content_preview")
    ),
    "head_revisions": lambda c: pg_documents.head_revisions("o", "n", {"kb://a": 0, "kb://b": 0}),
    "claim_due": _claimed,
    "list_projection": lambda c: source_documents.list_projection("o", "n", "kb://b", 3, 1),
    "contents": lambda c: source_documents.contents("o", "n", "kb://b", 3, 1),
    "title_projection": lambda c: source_documents.title_projection("o", "n", "kb://a", 3, 1),
    "a replay answer": lambda c: _replayed("plain"),
}


_A = ("the text of a", "said of kb://a")
_B = (ODD, "said of kb://b")
# The text and description each reader that opens a row serves from it.
_OPENED: dict[str, tuple[Callable[[Any], Any], Any]] = {
    "text_at": (
        lambda a: a,
        {
            u: {"content": text, "description": d, "hidden_json": "", "hidden_visible": []}
            for u, (text, d) in (("kb://a", _A), ("kb://b", _B))
        },
    ),
    "text_at of the description": (
        lambda a: a,
        {
            "kb://a": {"description": _A[1], "content_preview": _A[0]},
            "kb://b": {
                "description": _B[1],
                "content_preview": ODD.encode()[:220].decode("utf-8", "replace"),
            },
        },
    ),
    "claim_due": (
        lambda a: [(ns, uri, d["content"], d["description"]) for ns, uri, d in a],
        [("copy", "kb://a", *_A), ("n", "kb://a", *_A), ("n", "kb://b", *_B)],
    ),
    "list_projection": (
        lambda a: (a["content_preview"], a["description"]),
        (ODD.encode()[:220].decode("utf-8", "replace"), _B[1]),
    ),
    "contents": (lambda a: (a.content, a.description), _B),
    "a replay answer": (lambda a: a, ANSWER),
}
# What each reader that reads no text serves, from the plain fields.
_PLAIN = {
    "heads": (
        lambda a: {
            u: (h.row["title"], set(document_heads.TEXT_KEYS) & set(h.row)) for u, h in a.items()
        },
        {"kb://a": ("title of kb://a", set()), "kb://b": ("title of kb://b", set())},
    ),
    "heads of plain columns": (
        lambda a: {u: (h.row["title"], h.row["tags"], "content" in h.row) for u, h in a.items()},
        {"kb://a": ("title of kb://a", ["t"], False), "kb://b": ("title of kb://b", ["t"], False)},
    ),
    "head_revisions": (
        lambda a: {u: (r.version, r.text_bytes) for u, r in a.items()},
        {
            "kb://a": (3, len(b"the text of a")),
            "kb://b": (3, len(json.dumps(pg.keep_text(ODD)))),
        },
    ),
    "title_projection": (lambda a: a["title"], "title of kb://a"),
}


@pytest.mark.parametrize("reader", sorted(_READERS))
async def test_a_reader_serves_the_text_sealed_in_its_rows(conn: Any, reader: str) -> None:
    assert await _seal(conn) == 7  # three heads, three deliveries and the answer
    answer = await _READERS[reader](conn)
    served, want = {**_OPENED, **_PLAIN}[reader]
    assert served(answer) == want, answer


@pytest.mark.parametrize("reader", sorted(_OPENED))
async def test_a_reader_refuses_a_row_stored_plain(conn: Any, reader: str) -> None:
    """The boot seals every row stored plain before anything serves; a read of one fails."""
    with pytest.raises(RuntimeError, match="a row stored plain was read; the boot seal"):
        await _READERS[reader](conn)


async def test_a_sealed_heads_text_is_measured_and_previewed(conn: Any) -> None:
    await _seal(conn)
    revisions = await pg_documents.head_revisions("o", "n", {"kb://a": 0, "kb://b": 3})
    assert revisions["kb://a"].text_bytes == len(b"the text of a")
    assert revisions["kb://b"].text_bytes == 0  # ClickHouse holds that version
    listed = await source_documents.list_projection("o", "n", "kb://b", 3, 1)
    assert listed is not None
    assert listed["content_preview"] == ODD.encode()[:220].decode("utf-8", "replace")
    assert listed["description"] == "said of kb://b" and "content" not in listed


async def test_a_sealed_deliverys_description_is_read_without_its_text(conn: Any) -> None:
    await _seal(conn)
    # The list fields' own sealed copy serves it: the sealed text is not read.
    await conn.execute(f"UPDATE loom.knowledge_deliveries SET row = row - '{SEALED}'")
    got = await _text_at("n", "kb://b", columns=("description",))
    assert got == {"kb://b": {"description": "said of kb://b"}}


async def _keys(conn: Any) -> set[tuple[str, uuid.UUID]]:
    rows = await conn.fetch("SELECT namespace, key_id FROM loom.content_keys")
    return {(r["namespace"], r["key_id"]) for r in rows}


async def test_a_commit_stores_its_rows_sealed_under_a_key_postgres_made(conn: Any) -> None:
    row = _row("n", "kb://a", "u1", content="the written text", version=4)
    await pg_documents.commit(
        [row], over={"kb://a": 3}, targets={"kb://a": pg_documents.DOCUMENT_ROW}
    )
    delivery = await conn.fetchval(
        "SELECT row FROM loom.knowledge_deliveries "
        "WHERE namespace = 'n' AND source_uri = 'kb://a' AND version = 4"
    )
    assert SEALED in delivery and "content" not in delivery
    head = await conn.fetchval(
        "SELECT row FROM loom.knowledge_heads WHERE namespace = 'n' AND source_uri = 'kb://a'"
    )
    assert not set(document_heads.TEXT_KEYS) & set(head)
    assert head[CONTENT_BYTES] == len(b"the written text")
    assert await _keys(conn) == {("n", name_key_id("kb://a"))}
    got = await document_text.text_at("o", "n", {"kb://a": (4, True)}, columns=("content",))
    assert got == {"kb://a": {"content": "the written text"}}


async def _saga(conn: Any) -> str:
    """A saga's ledger row, which a step that deletes a key marks."""
    saga = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at) "
        "VALUES ('o', $1, 'namespace', 'n', now())",
        uuid.UUID(saga),
    )
    return saga


async def test_a_namespace_erasure_deletes_its_sources_keys_and_spares_a_copys(
    conn: Any,
) -> None:
    await _seal(conn)
    saga = await _saga(conn)
    with mutations.saga_scope(saga):
        await steps_pg._erase_knowledge_once("o", ["n"], None)
    # The org owed a retirement, and the saga's receipt waits for the generation it retires.
    assert await _owed(conn)
    assert await conn.fetchval("SELECT key_generation FROM loom.erasure_ledger") == 1
    assert ("copy", name_key_id("kb://a")) in await _keys(conn)
    assert ("n", name_key_id("kb://a")) not in await _keys(conn)
    assert ("n", name_key_id("kb://b")) not in await _keys(conn)
    copy = await _text_at("copy", "kb://a")
    assert copy == {"kb://a": {"content": "the text of a"}}


async def test_a_user_erasure_keeps_the_key_another_users_head_holds(conn: Any) -> None:
    # The first user's owed delivery of an older version of the second user's source.
    older = pg_documents.encode_row(_row("n", "kb://b", "u1", content=ODD, version=2))
    await _delivery(conn, "n", "kb://b", "u1", older, 2)
    await _seal(conn)
    await steps_pg._erase_knowledge_once("o", None, "u1")
    assert await _keys(conn) == {("n", name_key_id("kb://b"))}
    got = await _text_at("n", "kb://b")
    assert got == {"kb://b": {"content": ODD}}


async def test_a_dropped_last_row_takes_its_sources_key(conn: Any) -> None:
    await _seal(conn)
    await pg_documents.drop_version("o", "n", "kb://a", 3)
    assert ("n", name_key_id("kb://a")) not in await _keys(conn)
    assert ("n", name_key_id("kb://b")) in await _keys(conn)


async def _owed(conn: Any) -> bool:
    """Whether the org is owed a retirement of its wrap."""
    return bool(
        await conn.fetchval(
            "SELECT owed_since IS NOT NULL FROM loom.content_key_retirements WHERE org = 'o'"
        )
    )


async def test_a_purge_of_a_sources_last_rows_marks_its_org_owed_a_retirement(
    conn: Any,
) -> None:
    """The purge's transaction deletes the key of a source it leaves no row of and marks the
    org owed a retirement, which makes the dead key unreadable once it deletes the wrap the
    key sits under. The receipt of each saga the purge names waits for that retirement."""
    await _seal(conn)
    key_id = name_key_id("kb://a")
    await conn.execute(
        "UPDATE loom.knowledge_heads SET deleted = true WHERE namespace = 'n' "
        "AND source_uri = 'kb://a'"
    )
    sagas = [await _saga(conn) for _ in range(3)]
    assert not await _owed(conn)
    await pg_documents.delete_pg_knowledge_by_uris(
        "o",
        "n",
        ["kb://a"],
        doc_ids=[],
        floors=[2],
        floor_versions=[4],
        whole=[False],
        removed_at=[None],
        sagas=sagas[:2],
    )
    assert await _keys(conn) == {("n", name_key_id("kb://b")), ("copy", key_id)}
    assert await _owed(conn)
    rows = await conn.fetch("SELECT id::text AS id, key_generation FROM loom.erasure_ledger")
    marked = {r["id"]: r["key_generation"] for r in rows}
    assert [marked[s] for s in sagas] == [1, 1, None]


# The source whose versions a purge of older versions purges below its head.
_V = "kb://v"


def _text_of(version: int) -> str:
    return f"the text of {_V} at version {version}"


def _version(version: int) -> dict[str, Any]:
    return {**_row("n", _V, "u1", content=_text_of(version), version=version), "revision": version}


async def _versions(conn: Any, last: int) -> None:
    """Versions 1 to `last` of `_V`, each committed over the one before, their leases ended
    so a purge waits for no publisher."""
    for version in range(1, last + 1):
        over = {_V: version - 1} if version > 1 else {}
        targets = {_V: pg_documents.DOCUMENT_ROW}
        await pg_documents.commit([_version(version)], over=over, targets=targets)
    await conn.execute(
        "UPDATE loom.knowledge_deliveries SET lease_until = now() - interval '1 hour' "
        "WHERE source_uri = $1",
        _V,
    )


async def _key_of_v(conn: Any) -> bytes:
    ref = source_key_ref("o", "n", _V)
    return (await content_keys.stored_keys(conn, [ref]))[ref]


async def _purge_below_v(conn: Any, floor: int, sagas: list[str]) -> None:
    await pg_documents.delete_pg_knowledge_by_uris(
        "o",
        "n",
        [_V],
        doc_ids=[],
        floors=[floor],
        floor_versions=[floor],
        whole=[False],
        removed_at=[None],
        sagas=sagas,
    )


async def test_a_purge_below_a_head_rotates_its_sources_key(conn: Any) -> None:
    """Versions 1 to 3 of a source, version 3 published (its delivery settled, its copy
    kept). The purge below the head deletes versions 1 and 2 and rotates the source's key
    under the same id: version 3's delivery and copy open under the new key, version 1's
    sealed text, as freed pages, the WAL and base backups keep it, opens under the old key
    alone, and the org is owed the retirement that deletes the old key's wrap, which the
    purge's saga waits for. Fails when the purge keeps the source's key, which opens the
    purged versions for as long as the source lives."""
    await _versions(conn, 3)
    await pg_documents.complete("o", "n", _V, 3, token=pg_documents.COMMIT_TOKEN)
    first = await conn.fetchval(
        "SELECT row FROM loom.knowledge_deliveries WHERE source_uri = $1 AND version = 1", _V
    )
    old = await _key_of_v(conn)
    assert unseal_content(first[SEALED], old)["content"] == _text_of(1)
    saga = await _saga(conn)
    assert not await _owed(conn)

    await _purge_below_v(conn, 3, [saga])
    new = await _key_of_v(conn)
    assert new != old
    assert ("n", name_key_id(_V)) in await _keys(conn)
    left = await conn.fetch(
        "SELECT version FROM loom.knowledge_deliveries WHERE source_uri = $1", _V
    )
    assert [r["version"] for r in left] == [3]
    got = await document_text.text_at("o", "n", {_V: (3, True)}, columns=("content",))
    assert got == {_V: {"content": _text_of(3)}}
    copy = await conn.fetchval("SELECT row FROM loom.knowledge_published WHERE source_uri = $1", _V)
    assert unseal_content(copy[SEALED], new)["content"] == _text_of(3)
    with pytest.raises(InvalidTag):
        unseal_content(first[SEALED], new)
    assert await _owed(conn)
    assert await conn.fetchval("SELECT key_generation FROM loom.erasure_ledger") == 1


async def test_a_purge_of_named_revisions_rotates_their_sources_key(conn: Any) -> None:
    """An erasure's purge of a named revision below the head (`purge_revisions`) deletes its
    delivery and rotates the source's key, as a purge below a floor does."""
    await _versions(conn, 3)
    first = await conn.fetchval(
        "SELECT row FROM loom.knowledge_deliveries WHERE source_uri = $1 AND version = 1", _V
    )
    old = await _key_of_v(conn)
    saga = await _saga(conn)

    assert await pg_documents.delete_revisions("o", "n", [(_V, 1)], sagas=[saga])
    new = await _key_of_v(conn)
    assert new != old
    left = await conn.fetch(
        "SELECT version FROM loom.knowledge_deliveries WHERE source_uri = $1", _V
    )
    assert [r["version"] for r in left] == [2, 3]
    got = await document_text.text_at("o", "n", {_V: (2, True)}, columns=("content",))
    assert got == {_V: {"content": _text_of(2)}}
    with pytest.raises(InvalidTag):
        unseal_content(first[SEALED], new)
    assert await _owed(conn)
    assert await conn.fetchval("SELECT key_generation FROM loom.erasure_ledger") == 1


async def test_a_claim_that_read_the_old_key_opens_the_rotated_row_under_the_key_read_again(
    conn: Any,
) -> None:
    """A delivery claim whose statement began before a rotation committed, and that locked
    the row once it had, holds the row sealed under the new key beside the old key. Its
    publish reads the key again in a statement of its own, which opens the row. Fails when
    the claim's publish fails on the old key and counts an attempt."""
    await _versions(conn, 3)
    old = await _key_of_v(conn)
    assert await pg_documents.delete_revisions("o", "n", [(_V, 1)])
    row = await conn.fetchval(
        "SELECT row FROM loom.knowledge_deliveries WHERE source_uri = $1 AND version = 3", _V
    )
    claim = pg_documents.Delivery("o", "n", _V, 3, row, pg_documents.DOCUMENT_ROW, 1, 0, old)
    with pytest.raises(InvalidTag):
        claim.document()
    assert (await pg_delivery._opened(claim))["content"] == _text_of(3)


@pytest.fixture
async def loom_sessions(
    conn: Any, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Loom's own pool and sessions on this database, with a 500 ms statement timeout and
    the chart's one long place."""
    monkeypatch.setattr(pg, "transaction", _TRANSACTION)
    monkeypatch.setattr(pg, "dedicated", _DEDICATED)
    monkeypatch.setattr(pg, "_expected", None)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_dsn", dsn)
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 500)
    monkeypatch.setattr(settings, "pg_dedicated_long_max_sessions", 1)
    try:
        yield
    finally:
        await pg.close_pool()


def _take_back_in_a_request(uri: str = "kb://a") -> asyncio.Task[list[float]]:
    """`drop_version` of the source's version 3 in a task of its own, run as a request runs
    it: in a context answering a request, with a write deadline."""

    async def take_back() -> list[float]:
        pg.answer_request()
        write_deadline.start()
        return await pg_documents.drop_version("o", "n", uri, 3)

    return asyncio.create_task(take_back())


async def test_a_take_back_waits_out_an_erasure_in_its_process_past_the_statement_timeout(
    conn: Any, dsn: str, loom_sessions: None
) -> None:
    """A writer taking its commit back while an erasure in the same process holds the long
    place for its run (`saga_session`) and the namespace's document lock across its
    ClickHouse reads waits for the lock, past the statement timeout and the client timeout
    of a pooled connection, and then takes the source's key with its last row."""
    import asyncpg

    await _seal(conn)
    locked, finish = asyncio.Event(), asyncio.Event()

    async def erasure() -> None:
        step = await asyncpg.connect(dsn)
        try:
            async with pg.reserve_long(), step.transaction():
                await step.execute(
                    f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", "o", "n"
                )
                locked.set()
                await finish.wait()
        finally:
            await step.close()

    erasing = asyncio.create_task(erasure())
    try:
        await asyncio.wait_for(locked.wait(), 5)
        take_back = _take_back_in_a_request()
        await asyncio.sleep(2)
        assert not take_back.done()
    finally:
        finish.set()
        await erasing
    await asyncio.wait_for(take_back, 5)
    assert ("n", name_key_id("kb://a")) not in await _keys(conn)


async def test_a_take_back_stops_waiting_for_the_lock_at_its_write_deadline(
    conn: Any, dsn: str, loom_sessions: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the write deadline the commit is refused anyway: the wait for the namespace's
    document lock ends there with 504 REQUEST_DEADLINE, and the head and its key stay."""
    import asyncpg

    await _seal(conn)
    monkeypatch.setattr(write_deadline, "DEADLINE_S", 1.0)
    erasure = await asyncpg.connect(dsn)
    try:
        async with erasure.transaction():
            await erasure.execute(
                f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", "o", "n"
            )
            with pytest.raises(RequestDeadlineError):
                await asyncio.wait_for(_take_back_in_a_request(), 5)
    finally:
        await erasure.close()
    assert "kb://a" in await pg_documents.heads("o", "n", ["kb://a"])
    assert ("n", name_key_id("kb://a")) in await _keys(conn)


async def test_a_take_back_in_a_request_waits_for_a_short_place_as_background_work(
    conn: Any, loom_sessions: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A take-back is a write its request has committed to: it waits for a short place up to
    the statement timeout, not the request's `pg_acquire_wait_ms`."""
    await _seal(conn)
    monkeypatch.setattr(settings, "pg_dedicated_max_sessions", 1)
    monkeypatch.setattr(settings, "pg_acquire_wait_ms", 50)
    opened = asyncio.Event()

    async def suite_write() -> None:
        async with pg.dedicated():
            opened.set()
            await asyncio.sleep(0.25)

    writing = asyncio.create_task(suite_write())
    await asyncio.wait_for(opened.wait(), 5)
    await asyncio.wait_for(_take_back_in_a_request(), 5)
    await writing
    assert ("n", name_key_id("kb://a")) not in await _keys(conn)


async def _lock_waits(conn: Any) -> int:
    """Advisory lock waits in this test's database: the live server may share the Postgres
    server."""
    return int(
        await conn.fetchval(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        )
    )


async def _until_a_lock_wait(conn: Any) -> None:
    for _ in range(50):
        if await _lock_waits(conn):
            return
        await asyncio.sleep(0.1)
    pytest.fail("no take-back came to wait for the namespace's document lock")


async def test_a_commit_racing_a_purge_waits_for_its_lock_and_seals_under_the_new_key(
    conn: Any, loom_sessions: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit of version 4 sent while the purge below version 3 holds the namespace's
    document lock, having rotated the source's key, waits for the lock and seals under the
    key the purge made. Fails when a commit can make or read the source's key while the
    purge holds it, which seals a version under a key the purge deleted."""
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 10_000)
    monkeypatch.setattr(settings, "pg_commit_lock_timeout_ms", 10_000)
    await _versions(conn, 3)
    old = await _key_of_v(conn)
    made: list[bytes] = []
    marked, finish = asyncio.Event(), asyncio.Event()
    mark = content_keys.mark_deleted

    async def held_mark(c: Any, org: str, *sagas: str) -> None:
        await mark(c, org, *sagas)
        made.append(await _key_of_v(c))
        marked.set()
        await finish.wait()

    monkeypatch.setattr(content_keys, "mark_deleted", held_mark)
    purge = asyncio.create_task(_purge_below_v(conn, 3, []))
    try:
        await asyncio.wait_for(marked.wait(), 5)
        targets = {_V: pg_documents.DOCUMENT_ROW}
        commit = asyncio.create_task(
            pg_documents.commit([_version(4)], over={_V: 3}, targets=targets)
        )
        await _until_a_lock_wait(conn)
        assert not commit.done()
    finally:
        finish.set()
        await asyncio.wait_for(purge, 5)
    await asyncio.wait_for(commit, 5)
    (new,) = made
    assert new != old
    assert await _key_of_v(conn) == new
    got = await document_text.text_at("o", "n", {_V: (4, True)}, columns=("content",))
    assert got == {_V: {"content": _text_of(4)}}


async def test_a_take_back_stops_waiting_for_its_turn_at_its_write_deadline(
    conn: Any, dsn: str, loom_sessions: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A take-back waiting for its process's turn, held by one with a later deadline behind
    an erasure's lock, gives up at its own write deadline with 504 REQUEST_DEADLINE, and the
    head and its key stay."""
    import asyncpg

    await _seal(conn)
    erasure = await asyncpg.connect(dsn)
    try:
        async with erasure.transaction():
            await erasure.execute(
                f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", "o", "n"
            )
            holding = _take_back_in_a_request("kb://b")
            await _until_a_lock_wait(conn)
            monkeypatch.setattr(write_deadline, "DEADLINE_S", 1.0)
            with pytest.raises(RequestDeadlineError):
                await asyncio.wait_for(_take_back_in_a_request(), 5)
            assert not holding.done()
    finally:
        await erasure.close()
    await asyncio.wait_for(holding, 5)
    assert "kb://a" in await pg_documents.heads("o", "n", ["kb://a"])
    assert ("n", name_key_id("kb://a")) in await _keys(conn)


async def test_a_namespaces_take_backs_hold_one_short_place_while_an_erasure_holds_its_lock(
    conn: Any, dsn: str, loom_sessions: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move's four take-backs of one namespace, waiting behind an erasure's lock, wait in
    turn on one short place of the chart's three: a source write's lock session opens
    meanwhile, and every take-back finishes once the erasure lets go."""
    import asyncpg

    uris = ["kb://a", "kb://b", "kb://c", "kb://d"]
    await _document(conn, "n", "kb://c", "u1", content="the text of c")
    await _document(conn, "n", "kb://d", "u2", content="the text of d")
    await _seal(conn)
    monkeypatch.setattr(settings, "pg_dedicated_max_sessions", 3)
    erasure = await asyncpg.connect(dsn)
    try:
        async with erasure.transaction():
            await erasure.execute(
                f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", "o", "n"
            )
            take_backs = [_take_back_in_a_request(uri) for uri in uris]
            await _until_a_lock_wait(conn)
            # Past the statement timeout: how long a fourth session waits for a place.
            await asyncio.sleep(0.6)
            assert await _lock_waits(conn) == 1
            async with pg.lock_session():
                pass
            assert not any(t.done() for t in take_backs)
    finally:
        await erasure.close()
    await asyncio.wait_for(asyncio.gather(*take_backs), 5)
    assert await pg_documents.heads("o", "n", uris) == {}
    assert not {k for k in await _keys(conn) if k[0] == "n"}


@pytest.mark.parametrize("user_id", [None, "u1"])
async def test_an_erasure_deletes_the_key_a_source_clickhouse_alone_holds_kept(
    conn: Any, monkeypatch: pytest.MonkeyPatch, user_id: str | None
) -> None:
    """A namespace's erasure, and a user's, which locks the namespace only ClickHouse holds
    the user's source in once it finds the key there."""
    # The writer takes the head back while an older delivery is owed, which keeps the key;
    # once that delivery is published, only ClickHouse holds the source.
    older = pg_documents.encode_row(_row("n", "kb://a", "u1", content="older", version=2))
    await _delivery(conn, "n", "kb://a", "u1", older, 2)
    await _seal(conn)
    await pg_documents.drop_version("o", "n", "kb://a", 3)
    assert ("n", name_key_id("kb://a")) in await _keys(conn)
    await conn.execute(
        "DELETE FROM loom.knowledge_deliveries WHERE namespace = 'n' AND source_uri = 'kb://a'"
    )

    async def published(*_args: Any) -> AsyncIterator[list[tuple[str, str, str]]]:
        # ClickHouse also holds an address Postgres cannot store, which has no key.
        yield [("n", "kb://a", str(uuid.uuid4())), ("n", "kb://a\x00.md", str(uuid.uuid4()))]

    monkeypatch.setattr(steps_pg, "documents_in_clickhouse", published)
    await steps_pg._erase_knowledge_once("o", None if user_id else ["n"], user_id)
    # The user's scope leaves the second user's source and its key.
    left = {("n", name_key_id("kb://b"))} if user_id else set()
    assert {k for k in await _keys(conn) if k[0] == "n"} == left


async def test_a_seal_page_past_its_first_row_stops_at_its_byte_bound(conn: Any) -> None:
    """A document's text can be megabytes: a page of the boot's seal takes rows past its
    first only while the bytes stored before them are under the bound."""

    async def page(after: Any, max_bytes: int) -> tuple[int, Any]:
        async with conn.transaction():
            return await content_keys.seal_plain(conn, document_heads.HEADS, after, 1000, max_bytes)

    assert await page(None, 1) == (1, ("o", "copy", "kb://a"))
    assert await page(("o", "copy", "kb://a"), 1 << 20) == (2, ("o", "n", "kb://b"))
    assert await page(("o", "n", "kb://b"), 1 << 20) == (0, None)
    # A sealed row counts toward its page, which moves past it.
    assert await page(None, 1) == (0, ("o", "copy", "kb://a"))
    assert not await _heads_hold_text(conn)


async def _claim(conn: Any, key: str, *, days_ago: int = 0, expires: str = "1 day") -> None:
    """A request's claim of `key`, made `days_ago` and expiring in `expires`, which its
    answer's store finds under token 1."""
    await conn.execute(
        "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, "
        "state, lease_until, created_at, expires_at) VALUES ('o', $1, 's', 'memory.set', 'd', "
        "'running', now() + interval '1 min', now() - make_interval(days => $2), "
        "now() + $3::text::interval)",
        key,
        days_ago,
        expires,
    )
    idempotency._bound.set(("o", key, 1))


async def _answer_key(conn: Any, days_ago: int = 0) -> bytes | None:
    """The org's answer key of the UTC day `days_ago`."""
    key = await conn.fetchval(
        "SELECT key FROM loom.answer_keys WHERE org = 'o' "
        "AND day = ((now() - make_interval(days => $1)) AT TIME ZONE 'UTC')::date",
        days_ago,
    )
    return None if key is None else bytes(key)


async def _stored(conn: Any, key: str) -> Any:
    return await conn.fetchval(
        "SELECT response_body FROM loom.idempotency WHERE key_hash = $1", key
    )


async def test_an_answer_is_stored_sealed_under_its_orgs_key_of_the_day_and_replays_as_sent(
    conn: Any,
) -> None:
    await _claim(conn, "k")
    await idempotency._pg_store(
        "o", "k", "memory.set", 200, ANSWER, {"X-Loom-H": "1"}, "", {}, (), (), False
    )
    stored = await _stored(conn, "k")
    assert set(stored) == {SEALED} and "the answer's value" not in json.dumps(stored)
    assert unseal_content(stored[SEALED], await _answer_key(conn)) == ANSWER
    assert await _replayed("k") == ANSWER
    # The org's other answers of the day share its key.
    await _claim(conn, "k2")
    await idempotency._pg_store("o", "k2", "memory.set", 200, ANSWER, None, "", {}, (), (), False)
    assert await conn.fetchval("SELECT count(*) FROM loom.answer_keys") == 1
    assert await _replayed("k2") == ANSWER
    # One claimed the day before is sealed under that day's key.
    await _claim(conn, "yesterday", days_ago=1)
    await idempotency._pg_store(
        "o", "yesterday", "memory.set", 200, ANSWER, None, "", {}, (), (), False
    )
    assert await _answer_key(conn, 1) not in (None, await _answer_key(conn))
    sealed = (await _stored(conn, "yesterday"))[SEALED]
    assert unseal_content(sealed, await _answer_key(conn, 1)) == ANSWER
    assert await _replayed("yesterday") == ANSWER


async def test_the_expiry_sweep_deletes_the_key_of_a_day_whose_answers_all_expired(
    conn: Any,
) -> None:
    """An answer expires a day after its claim, so the key of the day before yesterday goes
    with its last answer; yesterday's and today's stay, as their answers may be live."""
    for days_ago in (2, 1, 0):
        await _claim(conn, f"k{days_ago}", days_ago=days_ago, expires=f"{1 - days_ago} days")
        await idempotency._pg_store(
            "o", f"k{days_ago}", "memory.set", 200, ANSWER, None, "", {}, (), (), False
        )
    assert await conn.fetchval("SELECT count(*) FROM loom.answer_keys") == 3
    assert (await idempotency.sweep_expired(10))[0] == 2
    assert await _answer_key(conn, 2) is None
    assert None not in (await _answer_key(conn, 1), await _answer_key(conn))
    assert await _replayed("k0") == ANSWER


async def _answer_key_counts(conn: Any) -> tuple[int, int, bool]:
    """The answer keys' count of deletes, the count their last rewrite covered, and whether
    a rewrite is owed."""
    row = await conn.fetchrow(
        "SELECT deletes, covered, owed_since IS NOT NULL AS owed FROM loom.content_key_rewrites "
        "WHERE relation = $1",
        key_tables.ANSWER_KEYS,
    )
    return (row["deletes"], row["covered"], row["owed"]) if row else (0, 0, False)


async def test_an_answers_erasure_deletes_its_orgs_key_and_owes_the_tables_rewrite(
    conn: Any, admin: Any
) -> None:
    """The expiry sweep leaves the key of a day whose answers may be live. The erasure
    deletes the org's key and counts the delete, so the table owes a rewrite, which leaves
    no page holding the key; a claim made after the erasure stores its answer under a key of
    its own, which replays."""
    await _claim(conn, "k")
    await idempotency._pg_store("o", "k", "memory.set", 200, ANSWER, None, "", {}, (), (), False)
    await _seal(conn)  # the plain answer too, under the same key
    key = await _answer_key(conn)
    assert key is not None
    await conn.execute("UPDATE loom.idempotency SET expires_at = now() WHERE key_hash = 'k'")
    assert (await idempotency.sweep_expired(10))[0] == 1
    assert await _answer_key(conn) == key
    saga = await _saga(conn)
    with mutations.saga_scope(saga):
        assert await steps_pg.delete_pg_idempotency("o") == 1  # the plain one, sealed
    assert await _answer_key(conn) is None
    assert await _answer_key_counts(conn) == (1, 0, True)
    assert await _pages_holding(admin, "loom.answer_keys", key) == 1
    # The saga's receipt waits for a rewrite that covers its count.
    assert not await pg_ledger.keys_retired("o", saga)
    assert await key_tables.owed() == [key_tables.ANSWER_KEYS]
    assert await key_tables.rewrite(key_tables.ANSWER_KEYS) == "rewritten"
    assert await _pages_holding(admin, "loom.answer_keys", key) == 0
    assert await _answer_key_counts(conn) == (1, 1, False)
    assert await pg_ledger.keys_retired("o", saga)
    # A run that deletes no key counts nothing, and the table owes no rewrite.
    assert await steps_pg.delete_pg_idempotency("o") == 0
    assert await _answer_key_counts(conn) == (1, 1, False)
    assert await key_tables.owed() == []
    await _claim(conn, "after")
    await idempotency._pg_store(
        "o", "after", "memory.set", 200, ANSWER, None, "", {}, (), (), False
    )
    assert await _answer_key(conn) not in (None, key)
    assert await _replayed("after") == ANSWER


async def test_an_answer_whose_key_a_fence_deleted_is_claimed_afresh(conn: Any) -> None:
    """Between an erasure's fence and its delete of the answers, a replay of one finds the
    key it was sealed under gone, or a later store's in its place: the answer is deleted as
    an expired one is, and a request would claim its idempotency key again."""
    await _seal(conn)
    await conn.execute("DELETE FROM loom.answer_keys")  # as the fence does
    await _claim(conn, "later")
    # Under a new key.
    await idempotency._pg_store(
        "o", "later", "memory.set", 200, ANSWER, None, "", {}, (), (), False
    )
    owner = idempotency.Scope(key="plain", org="o", subject="s")
    got = await idempotency.check_owned(owner, "memory.set", "d")
    assert got.hit is None and not got.conflict
    assert (
        await conn.fetchval("SELECT count(*) FROM loom.idempotency WHERE key_hash = 'plain'") == 0
    )
    assert await _replayed("later") == ANSWER


async def test_a_marker_written_over_a_reused_row_keeps_none_of_its_columns(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed answer's turn-key marker is written in place over the row its key left
    (an expired marker, or a claim): every column of the row is the marker's, its body
    sealed, and it reads back."""
    await conn.execute(
        "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, "
        "state, lease_until, status_code, response_body, response_headers, row_namespace, "
        "handler_checks, served_namespaces, served_items, created_at, expires_at) VALUES "
        "('o', 'turn', 'old', 'memory.set', 'd', 'running', now() + interval '1 min', 200, "
        "$1, '{\"X-Loom-H\": \"1\"}', 'n', '{\"o|n\": \"writer\"}', '{n}', "
        "'[[\"n\", \"https://docs.example.com/a\"]]', now() - interval '2 days', "
        "now() - interval '1 s')",
        ANSWER,
    )

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[Any]:
        yield conn

    monkeypatch.setattr(pg, "connection", connection)
    owner = idempotency.Scope(key="turn", org="o", subject="s")
    marker = {"run_id": "assistant-" + "0" * 32, "state": "completed"}
    await idempotency.record_marker(
        owner, marker, operation="assistant.ask", status_code=409, ttl_s=60
    )
    row = dict(await conn.fetchrow("SELECT * FROM loom.idempotency WHERE key_hash = 'turn'"))
    lived = (row.pop("expires_at") - row.pop("created_at")).total_seconds()
    assert set(row.pop("response_body")) == {SEALED}
    assert row == {
        "org": "o",
        "key_hash": "turn",
        "subject": "s",
        "operation": "assistant.ask",
        "request_digest": "",
        "state": "done",
        "lease_token": 1,
        "lease_until": None,
        "revisions": [],
        "status_code": 409,
        "response_headers": {},
        "row_namespace": None,
        "handler_checks": None,
        "served_namespaces": None,
        "served_items": None,
        "touched_labelled": None,
    }
    assert 0 < lived <= 60
    assert await idempotency.read_marker(owner) == marker


async def test_a_claim_from_before_the_orgs_fence_stores_no_answer(conn: Any) -> None:
    """A claim a commit marked `committed` is not fenced: its answer's store after the fence
    stores nothing, as the erasure deletes the claim and the key a store would make now
    outlives it."""
    await conn.execute(
        "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, "
        "state, lease_token, expires_at, created_at) VALUES ('o', 'committed', 's', "
        "'memory.set', 'd', 'committed', 1, now() + interval '1 day', now() - interval '1 s')"
    )
    await conn.execute(
        "INSERT INTO loom.idempotency_fences (org, fenced_at) VALUES ('o', clock_timestamp())"
    )
    idempotency._bound.set(("o", "committed", 1))
    await idempotency._pg_store(
        "o", "committed", "memory.set", 200, ANSWER, None, "", {}, (), (), False
    )
    row = await conn.fetchrow(
        "SELECT state, response_body FROM loom.idempotency WHERE key_hash = 'committed'"
    )
    assert (row["state"], row["response_body"]) == ("committed", None)


async def _held(conn: Any) -> bool:
    """Whether a session waits on a lock."""
    for _ in range(200):
        if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted)"):
            return True
        await asyncio.sleep(0.05)
    return False


async def test_an_answers_erasure_waits_for_a_store_and_deletes_the_key_it_made(
    conn: Any, dsn: str
) -> None:
    """A claim a commit marked `committed` is not fenced, so its answer's store goes on. The
    store holds the org's claim lock shared, so the fence waits for it, and the key the
    store made for the org's first answer goes with the fence: the erasure leaves no answer
    and no key."""
    import asyncpg

    await conn.execute("DELETE FROM loom.idempotency")  # the org's first answer is this one
    await conn.execute(
        "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, "
        "state, lease_token, expires_at) VALUES ('o', 'raced', 's', 'memory.set', 'd', "
        "'committed', 1, now() + interval '1 day')"
    )
    store = await asyncpg.connect(dsn)
    try:
        await pg.init_connection(store)
        stored = store.transaction()
        await stored.start()
        await pg.claim_lock(store, "o")
        key = (await idempotency.answer_keys_for(store, [("o", "raced")]))["o", "raced"]
        await store.execute(
            "UPDATE loom.idempotency SET state = 'done', status_code = 200, "
            "response_body = $1 WHERE org = 'o' AND key_hash = 'raced'",
            idempotency._seal_answer(ANSWER, key),
        )
        erased = asyncio.create_task(steps_pg.delete_pg_idempotency("o"))
        assert await _held(store)
        await stored.commit()
        assert await erased == 1
    finally:
        await store.close()
    assert await conn.fetchval("SELECT count(*) FROM loom.idempotency") == 0
    assert await _answer_key(conn) is None


async def test_the_boot_leaves_no_page_holding_the_text_it_sealed(conn: Any, admin: Any) -> None:
    pages = {
        "loom.knowledge_heads": b"the text of a",
        "loom.knowledge_deliveries": b"the text of a",
        "loom.idempotency": b"the answer's value",
    }
    for table, text in pages.items():
        assert await _pages_holding(admin, table, text) == 1
    await _seal(conn)
    for table, text in pages.items():
        assert await _pages_holding(admin, table, text) == 0
    # Marked: the next boot seals nothing.
    await _document(conn, "n", "kb://late", "u1", content="late")
    assert await content_keys.seal_at_boot(boot.sealed_tables()) == 0
