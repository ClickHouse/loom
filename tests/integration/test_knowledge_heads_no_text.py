"""Under the Postgres authority a document head holds no text (storage-authority.md,
"Knowledge documents"): a commit stores its head without its text, a publication keeps the
version's text for the restore horizon as a copy in `loom.knowledge_published`, the
upgrade's one-time step copies the text of the heads an earlier build stored and keeps every
head without it, a reconcile's hold owes a head again from its copy, a head past the horizon
or behind ClickHouse follows ClickHouse's row, and an erasure deletes the copies of its scope
("Published copies"). ClickHouse is a fake holding the rows a restore left."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import content_keys, mode_steps, org_quota, pg
from server.core.past_time import bound_time
from server.core.seal import SEALED
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import steps_pg
from server.knowledge.app import restore_reconcile, texts_boot
from server.knowledge.domain.document_heads import TEXT_KEYS
from server.knowledge.domain.sealed_documents import (
    CONTENT_BYTES,
    key_sql,
    open_document,
    seal_document,
    source_key_ref,
)
from server.knowledge.store import pg_documents
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

CREATED = datetime(2026, 1, 2, 3, 4, 5)
STEP = "texts_copied:knowledge_published"
# Two document versions, nanoseconds since the epoch: an older and a newer commit.
V1 = 1_700_000_000_000_000_000
V2 = 1_800_000_000_000_000_000


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A connection to a database of the test's own, which every Postgres call of Loom's
    code in the test runs on."""
    import asyncpg

    async with own_database() as dsn:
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
            yield c
        finally:
            await c.close()


def _row(
    namespace: str, uri: str, user_id: str, *, content: str, version: int, deleted: bool = False
) -> dict[str, Any]:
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
        "superseded_at": CREATED if deleted else None,
        "ingested_at": CREATED,
        "content_sha256": "c" * 64,
        "user_id": user_id,
        "actor": "user:a",
        "hidden_json": "",
        "hidden_visible": [],
        "access_json": '{"emails":["ann@example.com"]}',
    }


async def _head(
    conn: Any,
    row: dict[str, Any],
    *,
    committed: str = "0 hours",
    sealed: bool = False,
) -> None:
    """A head as an earlier build stored it, its text in its row: plain, or `sealed` under
    its source's key as content keys stored it, committed `committed` ago."""
    stored = pg_documents.encode_row(row)
    if sealed:
        ref = source_key_ref("o", row["namespace"], row["source_uri"])
        async with conn.transaction():
            keys = await content_keys.keys_for(conn, [ref])
        stored = seal_document(stored, keys[ref])
    await conn.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
        "deleted, user_id, row, committed_at) "
        "VALUES ('o', $1, $2, $3, 1, $4, $5, $6, now() - $7::text::interval)",
        row["namespace"],
        row["source_uri"],
        row["version"],
        row["superseded_at"] is not None,
        row["user_id"],
        stored,
        committed,
    )


async def _owed_delivery(conn: Any, row: dict[str, Any]) -> None:
    await conn.execute(
        "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version, user_id, "
        "row, targets, lease_until) VALUES ('o', $1, $2, $3, $4, $5, 1, now() - interval '1 s')",
        row["namespace"],
        row["source_uri"],
        row["version"],
        row["user_id"],
        pg_documents.encode_row(row),
    )


async def _stored_heads(conn: Any) -> dict[str, dict[str, Any]]:
    rows = await conn.fetch("SELECT namespace, source_uri, row FROM loom.knowledge_heads")
    return {f"{r['namespace']}/{r['source_uri']}": dict(r["row"]) for r in rows}


async def _copies(conn: Any) -> dict[str, dict[str, Any]]:
    """Each published copy's key columns and its row opened under its source's key."""
    rows = await conn.fetch(
        "SELECT c.namespace, c.source_uri, c.version, c.user_id, c.revision, c.doc_id, c.row, "
        f"{key_sql('c')} AS content_key FROM loom.knowledge_published c"
    )
    out = {}
    for r in rows:
        assert SEALED in r["row"] and "content" not in r["row"], "a copy keeps its text sealed"
        assert set(r["row"]) <= set(TEXT_KEYS), "a copy keeps the text keys alone"
        opened = open_document(r["row"], bytes(r["content_key"]))
        out[f"{r['namespace']}/{r['source_uri']}"] = {
            "version": int(r["version"]),
            "user_id": r["user_id"],
            "revision": int(r["revision"]),
            "doc_id": r["doc_id"],
            "content": opened["content"],
            "description": opened["description"],
        }
    return out


def _copy_of(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": row["version"],
        "user_id": row["user_id"],
        "revision": row["revision"],
        "doc_id": row["doc_id"],
        "content": row["content"],
        "description": row["description"],
    }


def _holds_no_text(head: dict[str, Any], content: str) -> None:
    assert not set(TEXT_KEYS) & set(head), sorted(set(TEXT_KEYS) & set(head))
    assert head[CONTENT_BYTES] == len(content.encode())


async def test_a_commit_stores_its_head_without_text_and_its_publication_keeps_a_copy(
    conn: Any,
) -> None:
    row = _row("n", "kb://a", "u1", content="the written text", version=4)
    await pg_documents.commit([row], over={}, targets={"kb://a": pg_documents.DOCUMENT_ROW})
    heads = await _stored_heads(conn)
    _holds_no_text(heads["n/kb://a"], "the written text")
    assert heads["n/kb://a"]["title"] == "title of kb://a"
    assert heads["n/kb://a"]["access_json"] == row["access_json"]
    assert await _copies(conn) == {}

    await pg_documents.complete_own([row])
    assert await conn.fetchval("SELECT count(*) FROM loom.knowledge_deliveries") == 0
    assert await _copies(conn) == {"n/kb://a": _copy_of(row)}


async def test_a_taken_over_publication_keeps_a_copy_of_the_version_its_head_is_at(
    conn: Any,
) -> None:
    old = _row("n", "kb://a", "u1", content="replaced", version=3)
    new = _row("n", "kb://a", "u1", content="kept", version=4)
    for row in (old, new):
        await pg_documents.commit(
            [row], over={"kb://a": 3} if row is new else {}, targets={"kb://a": 1}
        )
    await conn.execute("UPDATE loom.knowledge_deliveries SET lease_until = now() - interval '1 s'")
    claimed, _ = await pg_documents.claim_due(10, refused=[])
    assert sorted(c.version for c in claimed) == [3, 4]
    for c in claimed:
        await pg_documents.complete("o", "n", "kb://a", c.version, token=c.token)
    # Settled, and only the head's version copied: a replaced one is never read.
    assert await conn.fetchval("SELECT bool_and(settled) FROM loom.knowledge_deliveries")
    assert await _copies(conn) == {"n/kb://a": _copy_of(new)}


async def test_the_step_keeps_the_texts_within_the_horizon_and_no_head_holds_text(
    conn: Any,
) -> None:
    recent = _row("n", "kb://recent", "u1", content="recent text", version=3)
    sealed = _row("n", "kb://sealed", "u2", content="sealed text", version=3)
    old = _row("n", "kb://old", "u1", content="old text", version=3)
    owed = _row("n", "kb://owed", "u1", content="owed text", version=3)
    gone = _row("m", "kb://gone", "u1", content="", version=5, deleted=True)
    await _head(conn, recent)
    await _head(conn, sealed, sealed=True)
    await _head(conn, old, committed="3 days")
    await _head(conn, owed)
    await _owed_delivery(conn, owed)
    await _head(conn, gone)

    copied = await mode_steps.run_once(STEP, texts_boot.mode_step(None, Unfinished()))
    assert copied == 3
    heads = await _stored_heads(conn)
    for row in (recent, sealed, old, owed, gone):
        _holds_no_text(heads[f"{row['namespace']}/{row['source_uri']}"], row["content"])
        assert heads[f"{row['namespace']}/{row['source_uri']}"]["title"] == row["title"]
    # Past the horizon no copy; an owed delivery gets its copy at its publication.
    assert await _copies(conn) == {
        "n/kb://recent": _copy_of(recent),
        "n/kb://sealed": _copy_of(sealed),
        "m/kb://gone": _copy_of(gone),
    }
    # Run again from the start, it copies nothing twice.
    await conn.execute("DELETE FROM loom.mode_step_passes WHERE step = $1", STEP)
    assert await mode_steps.run_once(STEP, texts_boot.mode_step(None, Unfinished())) == 0
    assert await conn.fetchval("SELECT count(*) FROM loom.knowledge_published") == 3


async def test_a_hold_owes_a_head_again_from_its_copy_and_names_one_past_the_horizon(
    conn: Any,
) -> None:
    recent = _row("n", "kb://recent", "u1", content="recent text", version=3)
    old = _row("n", "kb://old", "u1", content="old text", version=3)
    await _head(conn, recent)
    await _head(conn, old, committed="3 days")
    await mode_steps.run_once(STEP, texts_boot.mode_step(None, Unfinished()))
    # A field changed in place since the publication is published as the head holds it.
    await conn.execute(
        "UPDATE loom.knowledge_heads SET row = jsonb_set(row, '{title}', '\"renamed\"') "
        "WHERE source_uri = 'kb://recent'"
    )
    keys = [("o", "n", "kb://recent"), ("o", "n", "kb://old")]
    left = await pg_documents.uncovered_of(keys)
    assert [(u.source_uri, u.version, u.user_id, u.deleted) for u in left] == [
        ("kb://old", 3, "u1", False)
    ]
    assert await pg_documents.hold_heads(keys) == 1
    held = await conn.fetchrow(
        f"SELECT d.row, d.lease_until = 'infinity' AS parked, {key_sql('d')} AS content_key "
        "FROM loom.knowledge_deliveries d WHERE d.source_uri = 'kb://recent'"
    )
    assert held["parked"]
    opened = pg_documents.decode_row(open_document(held["row"], bytes(held["content_key"])))
    assert (opened["content"], opened["description"]) == ("recent text", "said of kb://recent")
    assert (opened["title"], opened["version"]) == ("renamed", 3)
    assert [u.source_uri for u in await pg_documents.uncovered_of(keys)] == ["kb://old"]


async def test_a_held_tombstone_is_published_with_no_text(conn: Any) -> None:
    gone = _row("n", "kb://gone", "u1", content="erased long ago", version=5, deleted=True)
    await _head(conn, gone, committed="3 days")
    await mode_steps.run_once(STEP, texts_boot.mode_step(None, Unfinished()))
    assert await pg_documents.hold_tombstones("o", "n", {"kb://gone": 4}) == 0  # moved since
    assert await pg_documents.hold_tombstones("o", "n", {"kb://gone": 5}) == 1
    held = await conn.fetchrow(
        f"SELECT d.row, {key_sql('d')} AS content_key FROM loom.knowledge_deliveries d"
    )
    opened = pg_documents.decode_row(open_document(held["row"], bytes(held["content_key"])))
    assert (opened["content"], opened["description"], opened["hidden_json"]) == ("", "", "")
    assert opened["superseded_at"] == CREATED and opened["title"] == "title of kb://gone"


async def test_an_erasure_deletes_the_copies_of_its_scope(conn: Any) -> None:
    rows = [
        _row("n", "kb://a", "u1", content="a of u1", version=3),
        _row("n", "kb://b", "u2", content="b of u2", version=3),
        _row("m", "kb://c", "u1", content="c of u1", version=3),
        _row("k", "kb://d", "u2", content="d of u2", version=3),
    ]
    for row in rows:
        await _head(conn, row)
    await mode_steps.run_once(STEP, texts_boot.mode_step(None, Unfinished()))
    assert len(await _copies(conn)) == 4

    await steps_pg._erase_knowledge_once("o", ["n"], None)
    assert set(await _copies(conn)) == {"m/kb://c", "k/kb://d"}
    await steps_pg._erase_knowledge_once("o", None, "u1")
    assert set(await _copies(conn)) == {"k/kb://d"}


async def test_a_revision_purge_deletes_the_copies_of_the_revisions_it_names(conn: Any) -> None:
    old = _row("n", "kb://a", "u1", content="said once", version=3)
    new = {**_row("n", "kb://a", "u1", content="said again", version=4), "revision": 2}
    await pg_documents.commit([old], over={}, targets={"kb://a": pg_documents.DOCUMENT_ROW})
    await pg_documents.complete_own([old])
    await pg_documents.commit(
        [new], over={"kb://a": 3}, targets={"kb://a": pg_documents.DOCUMENT_ROW}
    )
    await pg_documents.complete_own([new])
    revisions = "SELECT revision FROM loom.knowledge_published ORDER BY revision"
    assert [r["revision"] for r in await conn.fetch(revisions)] == [1, 2]
    assert await pg_documents.revision_copies_left("o", "n", [("kb://a", 1)]) == 1

    await pg_documents.delete_revisions("o", "n", [("kb://a", 1), ("kb://b", 1)])
    assert [r["revision"] for r in await conn.fetch(revisions)] == [2]
    assert await pg_documents.revision_copies_left("o", "n", [("kb://a", 1)]) == 0
    assert await pg_documents.revision_copies_left("o", "n", [("kb://a", 2)]) == 1
    assert await pg_documents.revision_copies_left("o", "m", [("kb://a", 2)]) == 0


class _ClickHouse:
    """loom.documents as a restored ClickHouse holds it, read as the reconcile and
    `documents.follow_newest` read it: each source's newest version, and its row whole.
    It holds no privacy removal record."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.newest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["org"], row["namespace"], row["source_uri"])
            if key not in self.newest or row["version"] > self.newest[key]["version"]:
                self.newest[key] = row

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        if "state = 'purged'" in sql:
            return []
        if "FROM loom.documents FINAL" in sql:
            wanted = {(params["org"], params["ns"], u) for u in params["uris"]}
            return [r for k, r in self.newest.items() if k in wanted]
        if "since" in params:
            keys = [k for k, r in self.newest.items() if r["version"] >= params["since"]]
        else:
            keys = [tuple(k) for k in params["keys"] if tuple(k) in self.newest]
        return [
            {"org": k[0], "namespace": k[1], "source_uri": k[2], "v": self.newest[k]["version"]}
            for k in sorted(keys)
        ]


async def _commit(*rows: dict[str, Any], published: bool = False) -> None:
    """Commit each row as its source's first head; `published` keeps its copy, as its own
    publication does, and otherwise its delivery stays owed."""
    for row in rows:
        await pg_documents.commit(
            [row], over={}, targets={row["source_uri"]: pg_documents.DOCUMENT_ROW}
        )
    if published:
        await pg_documents.complete_own(list(rows))


async def _past_the_horizon(conn: Any, *uris: str) -> None:
    """These heads' publications older than the restore horizon: no delivery, no copy."""
    for table in ("knowledge_deliveries", "knowledge_published"):
        await conn.execute(f"DELETE FROM loom.{table} WHERE source_uri = ANY($1)", list(uris))


async def _copy_versions(conn: Any, uri: str) -> list[int]:
    rows = await conn.fetch(
        "SELECT version FROM loom.knowledge_published WHERE source_uri = $1 ORDER BY version",
        uri,
    )
    return [int(r["version"]) for r in rows]


async def _held(conn: Any) -> dict[str, dict[str, Any]]:
    """Each delivery a reconcile holds parked, opened."""
    rows = await conn.fetch(
        f"SELECT d.source_uri, d.row, {key_sql('d')} AS content_key "
        "FROM loom.knowledge_deliveries d WHERE d.lease_until = 'infinity'"
    )
    return {
        r["source_uri"]: pg_documents.decode_row(open_document(r["row"], bytes(r["content_key"])))
        for r in rows
    }


async def _documents_counted(conn: Any) -> int:
    return int(
        await conn.fetchval(
            "SELECT COALESCE(sum(n), 0) FROM loom.org_usage_counts WHERE org = 'o' AND unit = $1",
            org_quota.DOCUMENTS,
        )
    )


async def test_a_head_follows_clickhouses_row_and_keeps_its_text_as_a_copy(conn: Any) -> None:
    """A head still at the version its caller read moves onto ClickHouse's row: stored slim,
    committed at the row's version with no chunks recorded, the row's text kept as a copy,
    the document count following its liveness. A head that moved since and a row an erasure
    removed are left."""
    old = _row("n", "kb://a", "u1", content="old text", version=V1)
    await pg_documents.commit([old], over={}, targets={"kb://a": 1}, chunked={"kb://a"})
    await pg_documents.complete_own([old])
    gone = _row("n", "kb://a", "u2", content="deleted text", version=V2, deleted=True)
    assert await pg_documents.follow_clickhouse("o", "n", {"kb://a": (V1 - 1, gone)}) == set()
    erased = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO loom.erased_documents (org, namespace, doc_id) VALUES ('o', 'n', $1)",
        erased,
    )
    removed = {**gone, "doc_id": erased}
    assert await pg_documents.follow_clickhouse("o", "n", {"kb://a": (V1, removed)}) == set()
    assert await _documents_counted(conn) == 1

    assert await pg_documents.follow_clickhouse("o", "n", {"kb://a": (V1, gone)}) == {"kb://a"}
    head = await conn.fetchrow("SELECT * FROM loom.knowledge_heads WHERE source_uri = 'kb://a'")
    assert (head["version"], head["deleted"], head["user_id"]) == (V2, True, "u2")
    assert head["committed_at"] == bound_time(V2)
    assert (head["chunks_revision"], head["chunks_version"]) == (None, None)
    _holds_no_text(dict(head["row"]), "deleted text")
    assert await _copy_versions(conn, "kb://a") == [V1, V2]
    await conn.execute("DELETE FROM loom.knowledge_published WHERE version = $1", V1)
    assert await _copies(conn) == {"n/kb://a": _copy_of(gone)}
    assert await _documents_counted(conn) == 0


async def test_a_hold_leaves_a_delivery_the_publication_withheld(conn: Any) -> None:
    """A delivery of a head's version parked with `PURGED_NOT_PUBLISHED` is left as it is
    by the window hold and by the hold of named heads, and neither counts its head."""
    after = await conn.fetchval("SELECT now() - interval '1 hour'")
    await _commit(_row("n", "kb://a", "u1", content="text", version=V1))
    await conn.execute(
        "UPDATE loom.knowledge_deliveries SET last_error = $1, lease_until = 'infinity', "
        "fenced_until = now()",
        pg_documents.PURGED_NOT_PUBLISHED,
    )
    assert await pg_documents.hold_for_republish(after) == 0
    assert await pg_documents.hold_heads([("o", "n", "kb://a")]) == 0
    [left] = await conn.fetch("SELECT last_error FROM loom.knowledge_deliveries")
    assert left["last_error"] == pg_documents.PURGED_NOT_PUBLISHED


async def test_the_window_hold_takes_a_copy_published_since_the_heads_commit(
    conn: Any,
) -> None:
    """The heads committed since the point are held from their delivery or from a copy
    published since their commit; a copy published before it covers no commit of the head,
    which is listed with the head that has neither, alike before and after the hold."""
    after = await conn.fetchval("SELECT now() - interval '1 hour'")
    rows = {
        u: _row("n", f"kb://{u}", "u1", content=f"{u} text", version=V1)
        for u in ("copied", "owed", "stale", "bare", "old")
    }
    await _commit(rows["copied"], rows["stale"], rows["bare"], rows["old"], published=True)
    await _commit(rows["owed"])
    await _past_the_horizon(conn, "kb://bare")
    await conn.execute(
        "UPDATE loom.knowledge_heads SET committed_at = now() + interval '1 second' "
        "WHERE source_uri = 'kb://stale'"
    )
    await conn.execute(
        "UPDATE loom.knowledge_heads SET committed_at = now() - interval '3 days' "
        "WHERE source_uri = 'kb://old'"
    )
    left = ["kb://bare", "kb://stale"]
    assert [u.source_uri for u in await pg_documents.uncovered_since(after)] == left
    assert await pg_documents.hold_for_republish(after) == 2
    held = await _held(conn)
    assert sorted(held) == ["kb://copied", "kb://owed"]
    assert held["kb://copied"]["content"] == "copied text"
    assert [u.source_uri for u in await pg_documents.uncovered_since(after)] == left


async def test_past_the_horizon_a_head_clickhouse_holds_at_its_version_is_left(
    conn: Any,
) -> None:
    """A head committed since the point with no delivery and no copy is settled only where
    ClickHouse holds an older row of its source or none: a tombstone is held with no text,
    a live head follows the older row, and a live head of a source ClickHouse holds no row
    of is deleted and counted apart. One the restored ClickHouse holds at its version,
    text and all, is left as it is."""
    after = await conn.fetchval("SELECT now() - interval '1 hour'")
    restored, lost = [], []
    for uri, deleted in (("kb://gone", True), ("kb://live", False)):
        for which, out in (("kept", restored), ("lost", lost)):
            row = _row("n", f"{uri}-{which}", "u1", content="text", version=V2, deleted=deleted)
            await _commit(row)
            await _past_the_horizon(conn, row["source_uri"])
            out.append(row if which == "kept" else {**row, "version": V1, "content": "older"})
    await _commit(_row("n", "kb://live-none", "u1", content="text", version=V2))
    await _past_the_horizon(conn, "kb://live-none")
    ch = _ClickHouse(*restored, *lost)

    past = await restore_reconcile.past_horizon(after, [], ch)
    assert [(h.source_uri, h.deleted) for h in past] == [
        ("kb://gone-lost", True),
        ("kb://live-lost", False),
        ("kb://live-none", False),
    ]
    settled = await restore_reconcile.settle_past_horizon(past, ch)
    assert settled == restore_reconcile.Settled(held=1, followed=1, dropped=1)
    held = await _held(conn)
    assert list(held) == ["kb://gone-lost"]
    assert (held["kb://gone-lost"]["content"], held["kb://gone-lost"]["version"]) == ("", V2)
    heads = await conn.fetch("SELECT source_uri, version FROM loom.knowledge_heads")
    assert {h["source_uri"]: h["version"] for h in heads} == {
        "kb://gone-kept": V2,
        "kb://gone-lost": V2,
        "kb://live-kept": V2,
        "kb://live-lost": V1,
    }


async def test_after_a_postgres_restore_an_owed_head_follows_clickhouses_newer_row(
    conn: Any,
) -> None:
    """An owed head behind ClickHouse's newer row follows it; its restored delivery stays
    owed, and its publication of the older version keeps no copy."""
    await _commit(_row("n", "kb://a", "u1", content="restored", version=V1))
    newer = _row("n", "kb://a", "u2", content="kept by ClickHouse", version=V2)
    ch = _ClickHouse(newer)
    after = datetime(2025, 1, 1, tzinfo=UTC)

    assert await restore_reconcile.documents_ahead(after, ch, apply=False) == (1, 0)
    assert await restore_reconcile.documents_ahead(after, ch, apply=True) == (1, 0)
    [head] = (await pg_documents.heads("o", "n", ["kb://a"])).values()
    assert (head.row["version"], head.row["user_id"], head.owed) == (V2, "u2", False)
    assert await _copy_versions(conn, "kb://a") == [V2]

    await conn.execute("UPDATE loom.knowledge_deliveries SET lease_until = now() - interval '1 s'")
    [claimed], _ = await pg_documents.claim_due(10, refused=[])
    assert claimed.version == V1
    await pg_documents.complete("o", "n", "kb://a", V1, token=claimed.token)
    assert await _copy_versions(conn, "kb://a") == [V2]
    assert await restore_reconcile.documents_ahead(after, ch, apply=False) == (0, 0)
