"""The originals step of a document purge beside legal holds, on `clickhouse local` with
the production tables. Step 0 and the originals step run their own statements on stored
rows: an original or extraction artifact goes only when no live document or open job
needs it and no stored version of a document under an active hold names it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.knowledge.domain.legal_holds import MAX_ACTIVE_HOLDS, HoldsUnreadable
from server.knowledge.store import (
    blobs,
    document_purge,
    legal_holds,
    pg_documents,
    pg_knowledge_mirrors,
    pg_uploads,
)
from tests.unit import clickhouse_local

pytestmark = [
    pytest.mark.skipif(
        clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
    ),
    # the purge's own read of the holds, not the suite's stand-ins
    pytest.mark.legal_holds,
]

ORG = "acme"
MIRROR = "acl-" + "a1" * 12
# Made-up hashes of originals and artifacts, one letter each.
U, V, W, X, Y, Y2, Z, M1, M2, M3, M4 = (letter * 64 for letter in "uvwxyqzmnpr")
_TABLES = (
    "documents",
    "document_parses",
    "document_blobs",
    "blob_uploads",
    "knowledge_uploads",
    "knowledge_ingestions",
    "knowledge_source_archive_imports",
    "legal_holds",
    "knowledge_mirrors",
)
# Each address's first version is a row of an older month than its second, so both rows
# are stored. In team, docs://a to docs://a4 are purged below their second version, which
# names nothing: their first versions name X with the artifact V, then Z, W and U.
# docs://b (X, then Y) and docs://c (nothing, then Z as a deleted head) are held by
# address, docs://e (U, then Y2) through its source `plans`, and docs://d is a live
# document no hold covers (W). In the mirror, drive://m (M1, then M2) is of the source
# `plans` and drive://n (M1, then nothing) is purged below its second version.
_DOCUMENTS = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, tags, version, revision, superseded_at, ingested_at,
   blob_path, artifact_sha256)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://a', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '{X}', '{V}'),
  ('acme', 'team', 'docs://a', ['team'], 2, 2, NULL, '2026-12-01 10:00:00', '', ''),
  ('acme', 'team', 'docs://a2', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '{Z}', ''),
  ('acme', 'team', 'docs://a2', ['team'], 2, 2, NULL, '2026-12-01 10:00:00', '', ''),
  ('acme', 'team', 'docs://a3', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '{W}', ''),
  ('acme', 'team', 'docs://a3', ['team'], 2, 2, NULL, '2026-12-01 10:00:00', '', ''),
  ('acme', 'team', 'docs://a4', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '{U}', ''),
  ('acme', 'team', 'docs://a4', ['team'], 2, 2, NULL, '2026-12-01 10:00:00', '', ''),
  ('acme', 'team', 'docs://b', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '{X}', ''),
  ('acme', 'team', 'docs://b', ['team'], 2, 2, NULL, '2026-12-01 10:00:00', '{Y}', ''),
  ('acme', 'team', 'docs://c', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '', ''),
  ('acme', 'team', 'docs://c', ['team'], 2, 2, '2026-12-01 10:00:00', '2026-12-01 10:00:00',
   '{Z}', ''),
  ('acme', 'team', 'docs://e', ['source:plans'], 1, 1, NULL, '2026-10-01 10:00:00', '{U}', ''),
  ('acme', 'team', 'docs://e', ['source:plans'], 2, 2, NULL, '2026-12-01 10:00:00', '{Y2}', ''),
  ('acme', 'team', 'docs://d', ['team'], 1, 1, NULL, '2026-12-01 10:00:00', '{W}', ''),
  ('acme', '{MIRROR}', 'drive://m', ['source:plans'], 1, 1, NULL, '2026-10-01 10:00:00',
   '{M1}', ''),
  ('acme', '{MIRROR}', 'drive://m', ['source:plans'], 2, 2, NULL, '2026-12-01 10:00:00',
   '{M2}', ''),
  ('acme', '{MIRROR}', 'drive://n', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '{M1}', ''),
  ('acme', '{MIRROR}', 'drive://n', ['team'], 2, 2, NULL, '2026-12-01 10:00:00', '', '')
"""
_PURGED = ["docs://a", "docs://a2", "docs://a3", "docs://a4"]
_BYTES = "INSERT INTO loom.document_blobs (org, namespace, sha256, data, size) VALUES " + (
    ", ".join(
        [f"('acme', 'team', '{sha}', 'bytes', 5)" for sha in (U, V, W, X, Y, Y2, Z)]
        + [f"('acme', '{MIRROR}', '{sha}', 'bytes', 5)" for sha in (M1, M2)]
    )
)
_UPLOADS = "INSERT INTO loom.blob_uploads (org, namespace, sha256, user_id) VALUES " + (
    ", ".join(f"('acme', 'team', '{sha}', 'ana')" for sha in (U, V, W, X, Z))
)
_MIRRORS = (
    "INSERT INTO loom.knowledge_mirrors (org, namespace, mirror, deleted, version) "
    f"VALUES ('acme', 'team', '{MIRROR}', false, 1)"
)
# H-1 of team, on two documents and the source `plans`.
_HOLD = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 1, '{state}', 'M',
        [('document', 'docs://b', ''), ('document', 'docs://c', ''),
         ('source', 'plans', 'id-plans')],
        'human:ana@acme.com', '2026-12-03 09:30:00', {version})
"""


class _Seen(clickhouse_local.KeptCH):
    """KeptCH that keeps the text of every read it is sent."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.reads: list[str] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: Any = None,
        external_data: Any = None,
    ) -> list[Any]:
        self.reads.append(sql)
        return await super().query_all(sql, params, settings=settings, external_data=external_data)


@pytest.fixture
def ch(tmp_path: Path) -> _Seen:
    db = _Seen(tmp_path, *map(clickhouse_local.ddl, _TABLES))
    for rows in (_DOCUMENTS, _BYTES, _UPLOADS, _MIRRORS):
        asyncio.run(db.execute(rows))
    return db


def _hold(ch: _Seen, state: str, version: int) -> None:
    asyncio.run(ch.execute(_HOLD.format(state=state, version=version)))


def _purge_originals(ch: _Seen, namespace: str, uris: list[str]) -> list[str]:
    """Step 0 and the originals step of a purge of `uris` below their second version.
    Answers the originals and artifacts step 0 read of the purged versions."""

    async def purge() -> list[str]:
        floors = dict.fromkeys(uris, 2)
        plan = await document_purge._plan(ORG, namespace, uris, floors, None, ch)  # type: ignore[arg-type]
        await document_purge._delete_originals(ORG, namespace, plan.shas, ch)  # type: ignore[arg-type]
        return plan.shas

    return asyncio.run(purge())


def _stored(ch: _Seen, table: str, namespace: str) -> list[str]:
    rows = asyncio.run(
        ch.query_all(
            f"SELECT DISTINCT toString(sha256) AS sha FROM loom.{table} "
            "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY sha",
            {"org": ORG, "ns": namespace},
        )
    )
    return [str(r["sha"]) for r in rows]


def test_a_purge_keeps_what_a_stored_version_of_a_held_document_names(ch: _Seen) -> None:
    """Of the originals the purged versions name, W stays for the live document that
    names it, and X, Z and U for a stored version of a held document: an older version
    of one held by address, the head of a deleted one, an older version of one held
    through its source. V, which no held document names, goes with its upload record."""
    _hold(ch, "active", 1)
    assert _purge_originals(ch, "team", _PURGED) == sorted([U, V, W, X, Z])
    assert _stored(ch, "document_blobs", "team") == sorted([U, W, X, Y, Y2, Z])
    assert _stored(ch, "blob_uploads", "team") == sorted([U, W, X, Z])


def test_a_purge_with_no_active_hold_reads_the_holds_once_and_no_document_for_them(
    ch: _Seen,
) -> None:
    """A released hold keeps nothing: one keyed read of the holds answers that none is
    active, no document is read for them, and every original no live document names goes."""
    _hold(ch, "active", 1)
    _hold(ch, "released", 2)
    _purge_originals(ch, "team", _PURGED)
    of_holds = [sql for sql in ch.reads if "loom.legal_holds" in sql]
    assert len(of_holds) == 1 and "loom.documents" not in of_holds[0]
    assert "namespace = {ns:String}" in of_holds[0]
    assert _stored(ch, "document_blobs", "team") == sorted([W, Y, Y2])
    assert _stored(ch, "blob_uploads", "team") == [W]


def test_a_purge_keeps_the_artifact_an_open_ingestion_job_names(ch: _Seen) -> None:
    """With no hold, V stays with its upload record for the open job of team that names it
    as the artifact it stored. Z, which an ended job of team and an open job of another org
    name as their artifact, goes."""
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.knowledge_ingestions (org, namespace, ingestion_id, source_uri,"
            " upload_id, sha256, state, artifact_sha256, version) VALUES"
            " ('acme', 'team', '00000000-0000-0000-0000-000000000001', 'docs://g',"
            f" '00000000-0000-0000-0001-000000000001', '{M3}', 'processing', '{V}', 2),"
            " ('acme', 'team', '00000000-0000-0000-0000-000000000002', 'docs://h',"
            f" '00000000-0000-0000-0001-000000000002', '{M4}', 'ready', '{Z}', 2),"
            " ('org-b', 'team', '00000000-0000-0000-0000-000000000003', 'docs://g',"
            f" '00000000-0000-0000-0001-000000000003', '{M3}', 'processing', '{Z}', 2)"
        )
    )
    _purge_originals(ch, "team", _PURGED)
    assert _stored(ch, "document_blobs", "team") == sorted([V, W, Y, Y2])
    assert _stored(ch, "blob_uploads", "team") == sorted([V, W])


def test_a_mirror_s_purge_keeps_what_a_source_hold_of_its_namespace_names(ch: _Seen) -> None:
    """A mirror holds no hold of its own: the source target of its namespace's hold keeps
    the original an older version of the mirror's document of that source names."""
    _hold(ch, "active", 1)
    assert _purge_originals(ch, MIRROR, ["drive://n"]) == [M1]
    assert _stored(ch, "document_blobs", MIRROR) == sorted([M1, M2])


# ---- under the Postgres authority: the head committed in Postgres ----

_NAMES = ("source_uri", "version", "tags")  # the columns the originals step asks of a head


class _Postgres:
    """The Postgres reads of a purge's step 0 and originals step, stood in: the keyed read
    of the committed heads answers a head with `tags` per address and keeps each call,
    no commit is owed, no upload is open, the registry names the mirror's namespace, and
    the delete of the originals keeps what it is handed and deletes nothing."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tags: dict[str, list[str]]) -> None:
        self.tags = tags
        self.down = False  # the read of the committed heads fails
        self.asked: list[tuple[str, list[str], tuple[str, ...]]] = []
        self.registry: list[list[tuple[str, str]]] = []  # each read of the mirrors' registry
        self.handed: list[str] = []
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_documents, "heads", self.heads)
        monkeypatch.setattr(pg_documents, "owed_originals", self.none)
        monkeypatch.setattr(pg_uploads, "held_among", self.none)
        monkeypatch.setattr(pg_knowledge_mirrors, "owners_of", self.owners_of)
        monkeypatch.setattr(blobs, "delete", self.delete)

    async def heads(
        self, org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...] = ()
    ) -> dict[str, pg_documents.Head]:
        self.asked.append((namespace, sorted(uris), columns))
        if self.down:
            raise ConnectionError("postgres is down")
        head = {"version": 3, "revision": 3, "superseded_at": None}
        return {
            u: pg_documents.Head({**head, "source_uri": u, "tags": self.tags[u]}, True)
            for u in uris
            if u in self.tags
        }

    async def none(self, *_: Any, **__: Any) -> set[str]:
        return set()

    async def owners_of(
        self, keys: list[tuple[str, str]], *, live_only: bool = False
    ) -> dict[tuple[str, str], str]:
        # the mirror is not written `deleted`, so `live_only` answers the same
        self.registry.append(list(keys))
        return {k: "team" for k in keys if k == (ORG, MIRROR)}

    async def delete(self, org: str, namespace: str, shas: list[str], **_: Any) -> blobs.Deleted:
        self.handed += shas
        return blobs.Deleted(len(shas))

    def of_the_originals_step(self) -> list[tuple[str, list[str]]]:
        """The (namespace, addresses) of each read of the heads' source names."""
        return [(ns, uris) for ns, uris, columns in self.asked if columns == _NAMES]


def _older_version_names(ch: _Seen, namespace: str, uri: str, sha: str) -> None:
    """`uri` with an older version under no source tag that names `sha`, and a second
    version that names nothing."""
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, tags, version, revision,"
            " superseded_at, ingested_at, blob_path, artifact_sha256)"
            " SETTINGS optimize_on_insert = 0 VALUES"
            f" ('acme', '{namespace}', '{uri}', ['team'], 1, 1, NULL, '2026-10-01 10:00:00',"
            f" '{sha}', ''),"
            f" ('acme', '{namespace}', '{uri}', ['team'], 2, 2, NULL, '2026-12-01 10:00:00',"
            " '', '')"
        )
    )


def test_under_postgres_a_purge_keeps_what_a_version_names_at_an_address_held_through_its_committed_head(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse stores `docs://f` under no source tag, with an older version that names
    V; its head committed in Postgres carries `source:plans`, which H-1 holds. V, which
    the purged version of `docs://a` names too, stays; one keyed read asks the heads of
    the two addresses whose stored versions name it."""
    _hold(ch, "active", 1)
    _older_version_names(ch, "team", "docs://f", V)
    postgres = _Postgres(monkeypatch, {"docs://f": ["source:plans"]})
    assert _purge_originals(ch, "team", ["docs://a"]) == sorted([V, X])
    assert postgres.handed == []
    assert postgres.of_the_originals_step() == [("team", ["docs://a", "docs://f"])]


def test_under_postgres_a_mirror_s_purge_reads_the_committed_heads_of_the_mirror(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the mirror `drive://o` and the purged `drive://p` each store an older version
    that names M3. The head committed in Postgres at `drive://o` in the mirror carries
    `source:plans`, which the hold of the mirror's namespace names: M3 stays, and every
    read of the heads binds the mirror."""
    _hold(ch, "active", 1)
    _older_version_names(ch, MIRROR, "drive://o", M3)
    _older_version_names(ch, MIRROR, "drive://p", M3)
    postgres = _Postgres(monkeypatch, {"drive://o": ["source:plans"]})
    assert _purge_originals(ch, MIRROR, ["drive://p"]) == [M3]
    assert postgres.handed == []
    assert postgres.of_the_originals_step() == [(MIRROR, ["drive://o", "drive://p"])]
    assert {ns for ns, _, _ in postgres.asked} == {MIRROR}


def test_under_postgres_an_unread_committed_head_stops_the_originals_step(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(ch, "active", 1)
    _older_version_names(ch, "team", "docs://f", V)
    postgres = _Postgres(monkeypatch, {"docs://f": ["source:plans"]})

    async def purge() -> None:
        plan = await document_purge._plan(ORG, "team", ["docs://a"], {"docs://a": 2}, None, ch)  # type: ignore[arg-type]
        postgres.down = True
        await document_purge._delete_originals(ORG, "team", plan.shas, ch)  # type: ignore[arg-type]

    with pytest.raises(ConnectionError):
        asyncio.run(purge())
    assert postgres.handed == []


def test_under_postgres_more_active_holds_than_a_build_takes_stop_the_originals_step(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(ch, "active", 1)
    _older_version_names(ch, "team", "docs://f", V)
    postgres = _Postgres(monkeypatch, {"docs://f": ["source:plans"]})

    async def too_many(org: str, namespace: str, *, ch: Any = None) -> list[dict[str, Any]]:
        return [{}] * (MAX_ACTIVE_HOLDS + 1)

    monkeypatch.setattr(legal_holds, "active_rows", too_many)
    with pytest.raises(HoldsUnreadable):
        _purge_originals(ch, "team", ["docs://a"])
    assert postgres.handed == []


def test_under_postgres_a_head_under_a_source_no_hold_names_keeps_nothing(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An original that no version stored at a held address names goes in a held
    namespace: X stays for the held `docs://b`, V goes."""
    _hold(ch, "active", 1)
    _older_version_names(ch, "team", "docs://f", V)
    postgres = _Postgres(monkeypatch, {"docs://f": ["source:other"]})
    _purge_originals(ch, "team", ["docs://a"])
    assert postgres.handed == [V]


def test_under_postgres_a_purge_with_no_hash_left_reads_no_committed_head(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """U, the one hash the purged version of `docs://a4` names, is kept by the statement
    over the held documents ClickHouse lists: the heads are read by step 0 alone."""
    _hold(ch, "active", 1)
    postgres = _Postgres(monkeypatch, {})
    assert _purge_originals(ch, "team", ["docs://a4"]) == [U]
    assert postgres.handed == []
    assert len(postgres.asked) == 1 and postgres.of_the_originals_step() == []
    assert not any("groupUniqArray(sha)" in sql for sql in ch.reads)


def test_under_postgres_an_unread_list_of_the_addresses_stops_the_originals_step(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(ch, "active", 1)
    _older_version_names(ch, "team", "docs://f", V)
    postgres = _Postgres(monkeypatch, {"docs://f": ["source:plans"]})
    query_all = ch.query_all

    async def unread(sql: str, *args: Any, **kwargs: Any) -> list[Any]:
        """The client's own read, which fails the statement that lists the addresses."""
        if "groupUniqArray(sha)" in sql:
            raise ConnectionError("clickhouse is down")
        return await query_all(sql, *args, **kwargs)

    async def purge() -> None:
        plan = await document_purge._plan(ORG, "team", ["docs://a"], {"docs://a": 2}, None, ch)  # type: ignore[arg-type]
        monkeypatch.setattr(ch, "query_all", unread)
        await document_purge._delete_originals(ORG, "team", plan.shas, ch)  # type: ignore[arg-type]

    with pytest.raises(ConnectionError):
        asyncio.run(purge())
    assert postgres.handed == []


def test_under_postgres_holds_that_name_no_source_read_no_address_and_no_committed_head(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H-2 names the document `docs://b` alone. The statement over the held documents
    ClickHouse lists keeps X for it, and V goes after one read of the hold rows: no
    statement lists the addresses that name V and no head is read for the originals."""
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets,"
            " placed_by, placed_at, version) VALUES ('acme', 'team', 2, 'active', 'M',"
            " [('document', 'docs://b', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
    )
    _older_version_names(ch, "team", "docs://f", V)
    postgres = _Postgres(monkeypatch, {"docs://f": ["source:plans"]})
    assert _purge_originals(ch, "team", ["docs://a"]) == sorted([V, X])
    assert postgres.handed == [V]
    assert not any("groupUniqArray(sha)" in sql for sql in ch.reads)
    assert postgres.of_the_originals_step() == []
    assert len([sql for sql in ch.reads if sql.startswith(f"SELECT {legal_holds.COLS} ")]) == 1


def test_under_postgres_a_mirror_s_hold_read_reads_the_registry_once(
    ch: _Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold read of a mirror reads the mirror's registry row once, for the namespace
    whose holds it reads: the hold rows are read by that namespace's name, and what they
    cover is built for the mirror, where a source target alone covers. H-2 of the
    namespace names the address `drive://q` as a document: in the mirror a stored version
    there names M4 under a head with no held tag, and M4 is not kept."""
    _hold(ch, "active", 1)
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets,"
            " placed_by, placed_at, version) VALUES ('acme', 'team', 2, 'active', 'M',"
            " [('document', 'drive://q', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
    )
    _older_version_names(ch, MIRROR, "drive://o", M3)
    _older_version_names(ch, MIRROR, "drive://q", M4)
    postgres = _Postgres(monkeypatch, {"drive://o": ["source:plans"], "drive://q": ["team"]})
    assert asyncio.run(legal_holds.held_originals(ORG, MIRROR, [M3, M4], ch=ch)) == {M3}  # type: ignore[arg-type]
    assert postgres.registry == [[(ORG, MIRROR)]]
    assert postgres.of_the_originals_step() == [(MIRROR, ["drive://o", "drive://q"])]
