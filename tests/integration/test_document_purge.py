"""The privacy removal and purge of documents on the real schema: a removed document
leaves every read at once, a purge batch deletes every version and copy of it in every
table that holds one, `knowledge.restore` answers `purged`, and the audit trail names the
document by its address hash alone.

A defect these fail on: a table of `PURGED_TABLES` a statement does not reach or refuses,
a document written again at the address losing its live version, a live head still
carrying the removed `doc_id` read as written again, a record marked `purged` while a
row is left, and an audit row that carries the title or the address.

Each case runs the worker's batch on its own records, not a pass, so another test's
records are left alone. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeRestoreInput, KnowledgeUpsertInput
from server.knowledge.app import document_removals, writes
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.restore import handle_knowledge_restore
from server.knowledge.domain.removals import NoHolds, Removal
from server.knowledge.store import document_purge, documents
from server.knowledge.workers import document_purge as worker
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

ACTOR = "worker:knowledge-retention"
TITLE = "Quarterly roadmap secrets"


async def _add(org: str, ns: str, uri: str, content: str) -> Any:
    out = await writes.handle_knowledge_upsert(
        KnowledgeUpsertInput(org=org, namespace=ns, source_uri=uri, content=content, title=TITLE)
    )
    assert out.written, out
    return out


async def _remove(org: str, ns: str, uri: str) -> document_removals.RemoveResult:
    return await document_removals.privacy_remove(
        org, ns, [uri], cause="retention", source=None, pass_id="p_t1", actor=ACTOR, held=NoHolds()
    )


async def _records(org: str, ns: str, state: str) -> list[Removal]:
    return await document_removals.removals_where(org, ns, state=state, limit=100)


async def _purge(org: str, ns: str) -> tuple[int, int]:
    """The worker's batch over the namespace's removed records."""
    return await worker._purge_batch(org, ns, await _records(org, ns, "removed"), "p_t2")


def _left(ch_client: Any, org: str, ns: str, uri: str) -> dict[str, int]:
    """Rows of the address in each ClickHouse table of `PURGED_TABLES` that has a
    `source_uri` column, every version, no FINAL."""
    tables = [
        t.removeprefix("loom.") for t in document_purge.PURGED_TABLES if t.startswith("loom.")
    ]
    with_uri = {
        str(r[0])
        for r in ch_client.query(
            "SELECT table FROM system.columns WHERE database = 'loom' AND name = 'source_uri'"
            " AND table IN {t:Array(String)}",
            parameters={"t": tables},
        ).result_rows
    }
    out = {}
    for table in sorted(with_uri):
        n = ch_client.query(
            f"SELECT count() FROM loom.{table} WHERE org = {{o:String}}"
            " AND namespace = {n:String} AND source_uri = {u:String}",
            parameters={"o": org, "n": ns, "u": uri},
        ).result_rows[0][0]
        if n:
            out[table] = int(n)
    return out


def _audit(ch_client: Any, org: str, ns: str) -> list[tuple[str, str]]:
    return [
        (str(e), str(s))
        for e, s in ch_client.query(
            "SELECT event_type, subject FROM loom.audit_log WHERE org = {o:String}"
            " AND namespace = {n:String} AND startsWith(event_type, 'knowledge.document.')"
            " ORDER BY ts",
            parameters={"o": org, "n": ns},
        ).result_rows
    ]


def _restore(org: str, ns: str, uri: str) -> Any:
    return run(
        lambda: handle_knowledge_restore(
            KnowledgeRestoreInput(org=org, namespace=ns, source_uri=uri)
        )
    )


def test_a_removed_document_leaves_every_table(ch_client: Any) -> None:
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/roadmap.md"

    async def write_and_remove() -> tuple[document_removals.RemoveResult, Any]:
        await _add(org, ns, uri, "First draft of the roadmap.\n\nIt names the launch.")
        await _add(org, ns, uri, "Second draft of the roadmap.\n\nIt names the price.")
        return await _remove(org, ns, uri), await documents.get_one(org, ns, uri)

    removed, live = run(write_and_remove)
    assert removed.removed == [uri] and live is None
    before = _restore(org, ns, uri)
    assert (before.restored, before.reason, before.purge_cause) == (False, "purged", "retention")
    held = _left(ch_client, org, ns, uri)
    assert {"documents", "chunks", "chunk_supersessions", "document_parses"} <= set(held)

    assert run(lambda: _purge(org, ns)) == (1, 0)
    assert _left(ch_client, org, ns, uri) == {}
    (record,) = run(lambda: _records(org, ns, "purged"))
    assert record.source_uri == uri and record.pass_id == "p_t2"
    after = _restore(org, ns, uri)
    assert (after.reason, after.purge_cause, after.doc_id) == ("purged", "retention", record.doc_id)

    events = wait_until(
        lambda: (rows := _audit(ch_client, org, ns)) and len(rows) == 2 and rows,
        description="the removed and purged audit rows",
    )
    assert [e for e, _ in events] == ["knowledge.document.removed", "knowledge.document.purged"]
    for _, subject in events:
        assert address_sha256(uri) in subject
        assert uri not in subject and TITLE not in subject


def test_a_document_written_again_keeps_its_new_version(ch_client: Any) -> None:
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/plan.md"

    async def write_remove_write() -> int:
        await _add(org, ns, uri, "The old plan names a customer.")
        await _remove(org, ns, uri)
        return int((await _add(org, ns, uri, "The new plan names nobody.")).revision)

    revision = run(write_remove_write)
    assert run(lambda: _purge(org, ns)) == (1, 0)
    doc = run(lambda: documents.get_one(org, ns, uri))
    assert doc is not None and doc.content == "The new plan names nobody."
    assert doc.revision == revision
    old = ch_client.query(
        "SELECT count() FROM loom.documents WHERE org = {o:String} AND namespace = {n:String}"
        " AND source_uri = {u:String} AND revision < {r:UInt64}",
        parameters={"o": org, "n": ns, "u": uri, "r": revision},
    ).result_rows[0][0]
    assert old == 0


def test_a_live_head_with_the_removed_id_is_tombstoned_again(ch_client: Any) -> None:
    """A removal that recorded but stopped before its tombstone, as a restore racing it
    leaves the document: the batch tombstones it again, purges it whole and only then
    marks the record purged."""
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/race.md"

    async def write_and_record() -> None:
        await _add(org, ns, uri, "A document a restore brought back.")

        async def no_tombstone(*_: Any) -> None:
            return None

        kept = document_removals._tombstone
        document_removals._tombstone = no_tombstone  # type: ignore[assignment]
        try:
            await _remove(org, ns, uri)
        finally:
            document_removals._tombstone = kept  # type: ignore[assignment]
        assert await documents.get_one(org, ns, uri) is not None

    run(write_and_record)
    assert run(lambda: _purge(org, ns)) == (1, 0)
    assert run(lambda: documents.get_one(org, ns, uri)) is None
    assert _left(ch_client, org, ns, uri) == {}
    events = wait_until(
        lambda: (rows := _audit(ch_client, org, ns)) and len(rows) == 3 and rows,
        description="the removed, removed again and purged audit rows",
    )
    assert [e for e, _ in events].count("knowledge.document.removed") == 2


def test_a_transcripts_turn_map_is_purged(ch_client: Any) -> None:
    from tests.integration.test_discussion_turns import _listed, _write_recording

    org, ns = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}"
    f = _listed(uuid.uuid4().hex[:10])

    async def write_and_remove() -> None:
        await _write_recording(org, ns, f)
        await _remove(org, ns, f["uri"])

    run(write_and_remove)

    def turns() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.discussion_turns WHERE org = {o:String}"
                " AND namespace = {n:String}",
                parameters={"o": org, "n": ns},
            ).result_rows[0][0]
        )

    assert turns() == 1
    assert run(lambda: _purge(org, ns)) == (1, 0)
    assert turns() == 0
    assert _left(ch_client, org, ns, f["uri"]) == {}


@pytest.mark.parametrize("cause", ["source_retired", "deleted"])
def test_a_removal_takes_only_a_privacy_cause(cause: str) -> None:
    with pytest.raises(ValueError):
        run(
            lambda: document_removals.privacy_remove(
                "o", "n", ["u"], cause=cause, source=None, pass_id="p", actor=ACTOR, held=NoHolds()
            )
        )


def test_the_record_keeps_the_removal_time(ch_client: Any) -> None:
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/time.md"
    start = datetime.now(UTC)

    async def write_and_remove() -> Removal | None:
        await _add(org, ns, uri, "Text.")
        await _remove(org, ns, uri)
        return await document_removals.removal_of(org, ns, uri)

    record = run(write_and_remove)
    assert record is not None and record.state == "removed" and record.changed_at is not None
    assert record.changed_at.replace(tzinfo=None) >= start.replace(tzinfo=None, microsecond=0)
