"""The originals step of a document purge beside legal holds, on `clickhouse local` with
the production tables. Step 0 and the originals step run their own statements on stored
rows: an original or extraction artifact goes only when no live document or open job
needs it and no stored version of a document under an active hold names it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.store import document_purge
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
U, V, W, X, Y, Y2, Z, M1, M2 = (letter * 64 for letter in "uvwxyqzmn")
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
# docs://b (X, then Y) and docs://c (Z, then Z again as a deleted head) are held by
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
  ('acme', 'team', 'docs://c', ['team'], 1, 1, NULL, '2026-10-01 10:00:00', '{Z}', ''),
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


def test_a_mirror_s_purge_keeps_what_a_source_hold_of_its_namespace_names(ch: _Seen) -> None:
    """A mirror holds no hold of its own: the source target of its namespace's hold keeps
    the original an older version of the mirror's document of that source names."""
    _hold(ch, "active", 1)
    assert _purge_originals(ch, MIRROR, ["drive://n"]) == [M1]
    assert _stored(ch, "document_blobs", MIRROR) == sorted([M1, M2])
