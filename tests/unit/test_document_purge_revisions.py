"""`purge_revisions` and `revision_residue` on a recording client: the named revisions of
a document go with their chunks, vectors and every row naming them, the head and the
revisions not named stay, and a revision at or above the head is never named.

A defect these fail on: a delete that binds the head's revision or version, one keyed by
a floor (which would take every revision below it), an original another kept revision
still names deleted, or a table that holds a revision's text left out of the purge."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import authority_copy
from server.knowledge.store import document_purge
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import tables

ORG, NS = "acme", "wiki"
URI = "wiki://acme/notes"


class _World:
    def __init__(self) -> None:
        self.log: list[str] = []
        self.versions: list[list[tuple[str, int]]] = []
        self.deleted_shas: list[list[str]] = []
        self.carried: list[dict[str, int]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def head_facts(org: str, ns: str, uris: list[str], *, ch: Any = None) -> dict:
        return {u: {"revision": 3, "doc_id": "D", "superseded_at": None} for u in uris if u == URI}

    async def delete_versions(org: str, ns: str, part: list, *, ch: Any = None) -> None:
        w.log.append("chunks.delete_versions")
        w.versions.append(list(part))

    async def request_purge(spec: Any, org: str, ns: str, **kw: Any) -> None:
        w.log.append("request_purge")

    async def needed(org: str, ns: str, shas: list[str], *, ch: Any = None) -> set[str]:
        return set()

    async def delete(org: str, ns: str, shas: list[str], *, ch: Any = None) -> Any:
        w.deleted_shas.append(list(shas))
        return document_purge.blobs.Deleted(len(shas))

    async def carry(org: str, ns: str, floors: dict[str, int], *, ch: Any = None) -> None:
        w.log.append("carry_decisions")
        w.carried.append(dict(floors))

    async def no_marker(ch: Any = None) -> None:
        return None

    monkeypatch.setattr(document_purge.documents, "head_facts", head_facts)
    monkeypatch.setattr(document_purge.chunks, "delete_versions", delete_versions)
    monkeypatch.setattr(document_purge.index_state, "request_purge", request_purge)
    monkeypatch.setattr(document_purge.blobs, "needed", needed)
    monkeypatch.setattr(document_purge.blobs, "delete", delete)
    monkeypatch.setattr(document_purge.held_items, "carry_decisions", carry)
    monkeypatch.setattr(document_purge.pg, "enabled", lambda: False)
    monkeypatch.setattr(authority_copy, "marker", no_marker)
    return w


def _client() -> RecordingCH:
    """Three stored revisions of URI: 1 and 2 below the head 3, version 10 x revision;
    revision 1's original is its own, revision 2 shares the head's."""
    ch = RecordingCH()
    ch.on(
        "FROM loom.documents WHERE",
        [
            {
                "source_uri": URI,
                "revision": 1,
                "version": 10,
                "blob_path": "b1",
                "artifact_sha256": "",
            },
            {
                "source_uri": URI,
                "revision": 2,
                "version": 20,
                "blob_path": "b3",
                "artifact_sha256": "",
            },
            {
                "source_uri": URI,
                "revision": 3,
                "version": 30,
                "blob_path": "b3",
                "artifact_sha256": "",
            },
        ],
    )
    ch.on("FROM loom.document_parses", [{"source_uri": URI, "version": 11}])
    return ch


async def test_the_named_revisions_go_and_the_head_and_the_others_stay(world: _World) -> None:
    ch = _client()
    plan = await document_purge.purge_revisions(ORG, NS, {URI: [1, 3, 9]}, ch=ch)
    # Revision 3 is the head and 9 is past it: neither is named.
    assert plan.pairs == [(URI, 1)]
    assert plan.vpairs == [(URI, 10)] and plan.ppairs == [(URI, 11)]
    assert world.versions == [[(URI, 10)]]
    assert "request_purge" in world.log
    assert world.carried == [{URI: 3}]
    deletes = [s for s in ch.statements(kind="execute") if s.sql.startswith("DELETE FROM")]
    tables_hit = [s.sql.split(" WHERE ")[0].removeprefix("DELETE FROM ") for s in deletes]
    assert tables_hit[-1] == "loom.documents"
    # Every table the residue counts, but the chunks and their vector copies
    # `delete_versions` takes, and the extractor audit samples.
    named = {t for t, _p, _w in document_purge._NAMED} - {"loom.chunks", "loom.chunk_ivf"}
    assert named | {document_purge.AUDIT_TABLE} == set(tables_hit)
    for s in deletes:
        bound = {k: v for k, v in s.params.items() if k in ("pairs", "vpairs", "ppairs", "rows")}
        named = {tuple(p) for v in bound.values() for p in v}
        assert named <= {(URI, 1), (URI, 10), (URI, 11)}, s.sql
        # No delete keys by a floor, which would take every revision below it.
        assert "transform(" not in s.sql
    # b3 is the head's original too: only b1 goes.
    assert world.deleted_shas == [["b1"]]


async def test_a_head_revision_alone_purges_nothing(world: _World) -> None:
    ch = _client()
    plan = await document_purge.purge_revisions(ORG, NS, {URI: [3]}, ch=ch)
    assert plan.pairs == []
    assert not ch.statements(kind="execute")
    assert world.versions == []


async def test_the_residue_counts_the_plans_rows_still_stored(world: _World) -> None:
    ch = RecordingCH()
    ch.on("SELECT count() AS n FROM loom.documents", [{"n": 1}])
    ch.on("SELECT count() AS n FROM loom.chunks", [{"n": 4}])
    ch.on("SELECT count() AS n FROM", [{"n": 0}])
    plan = document_purge.RevisionPlan(pairs=[(URI, 1)], vpairs=[(URI, 10)], ppairs=[(URI, 11)])
    assert await document_purge.revision_residue(ORG, NS, plan, ch=ch) == {
        "loom.documents": 1,
        "loom.chunks": 4,
    }
    assert (
        await document_purge.revision_residue(ORG, NS, document_purge.RevisionPlan(), ch=ch) == {}
    )


def test_the_revision_purge_names_each_table_by_the_pairs_its_predicate_binds() -> None:
    known = {f"loom.{t}" for t in tables()}
    assert {t for t, _p, _w in document_purge._NAMED} <= known
    assert all(f"{{{pairs}:" in where for _t, pairs, where in document_purge._NAMED)


async def test_under_postgres_the_named_revisions_deliveries_and_copies_go_first(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revision purge under the Postgres authority leaves a named revision's
    published copy, whose text would stay for the restore horizon, or its residue does not
    count one."""
    pg_documents = document_purge.pg_documents
    sent: list[tuple[str, list[tuple[str, int]]]] = []

    async def deliveries(org: str, ns: str, pairs: list[tuple[str, int]]) -> list[float]:
        sent.append(("deliveries", list(pairs)))
        return [0.5]

    async def waited(leases: list[float]) -> None:
        sent.append(("wait_out", []))

    async def copies(org: str, ns: str, pairs: list[tuple[str, int]]) -> None:
        sent.append(("copies", list(pairs)))

    async def left(org: str, ns: str, pairs: list[tuple[str, int]]) -> int:
        return len(pairs)

    monkeypatch.setattr(document_purge.pg, "enabled", lambda: True)
    monkeypatch.setattr(document_purge.pg, "wait_out", waited)
    monkeypatch.setattr(pg_documents, "delete_revision_deliveries", deliveries)
    monkeypatch.setattr(pg_documents, "delete_revision_copies", copies)
    monkeypatch.setattr(pg_documents, "revision_deliveries_left", left)
    monkeypatch.setattr(pg_documents, "revision_copies_left", left)
    ch = _client()
    plan = await document_purge.purge_revisions(ORG, NS, {URI: [1, 3]}, ch=ch)
    assert sent == [("deliveries", [(URI, 1)]), ("wait_out", []), ("copies", [(URI, 1)])]

    ch = RecordingCH()
    ch.on("SELECT count() AS n FROM", [{"n": 0}])
    assert await document_purge.revision_residue(ORG, NS, plan, ch=ch) == {
        "pg:loom.knowledge_deliveries": 1,
        "pg:loom.knowledge_published": 1,
    }
