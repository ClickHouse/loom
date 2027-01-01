"""What the block of a document read at a past time or by revision states: whether the
instant it names is settled, whether a delete in the second asked decides the answer,
and whether a search left out a document it could return because its passages of then
are stored under another embedding model. A document read leaves no such ingestion
out: it serves each one live then under whichever model stores it. A read by revision
answers today's description beside today's title, and the block says so. For a reader of
the namespace's derived shadow, an ingestion stored there is judged by the retirements
filed under the shadow's name, and another person's kept revision of a document stored
there is no ingestion of the document.

The cases that read the ingestions under another model run the statements on
clickhouse-local against the real `loom.chunks` and `loom.chunk_supersessions`; they
skip without the `clickhouse` binary.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core import audit_label, label_scope, naming, request_work
from server.core.ch_params import FIELD_BYTES
from server.core.datetimes import utc_now
from server.core.label_scope import LabelScope
from server.core.past_time import KIND_LEVELS, record_bound_ns, settle_seconds
from server.core.per_item_scope import Rows
from server.knowledge.api.models_knowledge import (
    KnowledgeDeleteInput,
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
)
from server.knowledge.app import document_reads, lexical_leg, past_time, writes
from server.knowledge.app import knowledge_search as live
from server.knowledge.app.search import ChunkHit
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import datasets as datasets_store
from server.knowledge.store import documents as documents_store
from server.knowledge.store import past_time as past_store
from server.knowledge.store.documents import DocumentRow
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, RecordedCH, ddl, run
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.withheld_copies import withhold

ORG, NS, URI = "acme", "team", "notes/plan.md"
TODAYS, EARLIER = "model-now", "model-before"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """The time a read takes as now, held still, in a namespace that stores ingestions
    older than any time asked, with no retention window, imported document, erasure,
    restore or withheld copy."""
    held = utc_now()
    monkeypatch.setattr(past_time, "utc_now", lambda: held)
    monkeypatch.setattr(past_time, "namespace_retention_days", AsyncMock(return_value=0))
    monkeypatch.setattr(past_store, "holds_imported", AsyncMock(return_value=False))
    monkeypatch.setattr(past_time.ledger_reads, "unfinished_reaching", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retained_from", AsyncMock(return_value=1))
    monkeypatch.setattr(past_store, "restores_after", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retirements", AsyncMock(return_value={}))
    monkeypatch.setattr(past_store, "retired_in_second", AsyncMock(return_value=0))
    return held


def _stamp(now: datetime, seconds_ago: float) -> int:
    return record_bound_ns(now - timedelta(seconds=seconds_ago))


def _head(
    now: datetime, version: int, revision: int, content: str = "text", **over: Any
) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        doc_id="doc-1",
        content=content,
        version=version,
        ingested_at=now,
        revision=revision,
        **over,
    )


def _passage(
    now: datetime, version: int, revision: int, source_class: str = "asserted"
) -> dict[str, Any]:
    return {
        "chunk_idx": 0,
        "content": "text",
        "chunk_metadata": f'{{"revision": {revision}}}',
        "doc_version": version,
        "ingested_at": now,
        "user_id": "-",
        "hidden_reason": "",
        "hidden": 0,
        "source_class": source_class,
        "namespace": NS,
        "label_set_id": 0,
        "reach_removed": [],
    }


def _revisions(
    now: datetime, monkeypatch: pytest.MonkeyPatch, seconds_ago: float, **head: Any
) -> DocumentRow:
    """A document at revision 2 whose revision 1 was ingested `seconds_ago`; the head
    row carries `head`."""
    stamp = _stamp(now, seconds_ago)
    row = _head(now, stamp + 1, revision=2, **head)
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=row))
    monkeypatch.setattr(
        past_store, "passages_of_revision", AsyncMock(return_value=[_passage(now, stamp, 1)])
    )
    return row


async def _by_revision(revision: int) -> KnowledgeGetOutput:
    return await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, revision=revision)
    )


@pytest.mark.parametrize(
    ("seconds_ago", "settled"),
    [(1.0, False), (settle_seconds() + 60, True)],
    ids=["inside the settle window", "older than the settle window"],
)
async def test_a_read_by_revision_is_pending_while_its_ingestion_may_still_land(
    now: datetime, monkeypatch: pytest.MonkeyPatch, seconds_ago: float, settled: bool
) -> None:
    """Fails when the block of a read by revision calls the ingestion's stamp settled
    inside the settle window, or lists `pending` for one older than the window: the
    head revision (answered whole) and an earlier one (answered as passages) alike."""
    _revisions(now, monkeypatch, seconds_ago)
    for revision, level in ((2, "exact"), (1, "identified")):
        got = await _by_revision(revision)
        block = got.history_coverage
        assert block is not None and (got.found, got.as_recorded) == (True, level)
        assert block.precision.settled is settled
        assert ("pending" in [g.reason for g in block.gaps]) is not settled


async def test_a_read_by_revision_serves_properties_only_with_the_text(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `exact` answer drops the properties of the text it returns, or an
    `identified` answer, which returns passages and no text, serves today's."""
    _revisions(
        now, monkeypatch, settle_seconds() + 60, content="---\nstatus: accepted\n---\n# Plan\n"
    )
    served = {}
    for revision in (2, 1):
        got = await _by_revision(revision)
        served[got.as_recorded] = got.properties
    assert served == {"exact": {"status": "accepted"}, "identified": None}


async def test_a_read_by_revision_answers_todays_description(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read by revision answers today's title without today's description,
    whether it answers the head revision whole or an earlier one as passages; when the
    block of passages does not name the description among today's or in the level's
    reason; or when a document deleted since answers either, or its block names either."""
    described = "How the team rolls back a release."
    head = _revisions(now, monkeypatch, 60.0, title="Rollback", description=described)
    whole, passages = await _by_revision(2), await _by_revision(1)
    for got, level in ((whole, "exact"), (passages, "identified")):
        assert (got.as_recorded, got.title, got.description) == (level, "Rollback", described)
    block = passages.history_coverage
    assert block is not None and "description" in block.todays
    assert "description" in str(block.kinds[0].reason)
    deleted = head.model_copy(update={"superseded_at": now})
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=deleted))
    got = await _by_revision(1)
    assert (got.found, got.since, got.title, got.description) == (True, "deleted", None, None)
    block = got.history_coverage
    assert block is not None and block.todays == ["access"]
    assert "title" not in str(block.kinds[0].reason) and "title" not in block.summary.lower()


async def test_an_earlier_revision_names_the_class_its_passages_were_written_with(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of an earlier revision, answered as its passages, labels them with
    the class the head row holds now rather than the class they were written with."""
    _revisions(now, monkeypatch, 60.0, source_class="imported")
    stamp = _stamp(now, 60.0)
    written = AsyncMock(return_value=[_passage(now, stamp, 1, source_class="derived")])
    monkeypatch.setattr(past_store, "passages_of_revision", written)
    whole, passages = await _by_revision(2), await _by_revision(1)
    assert (whole.as_recorded, whole.source_class) == ("exact", "imported")
    assert (passages.as_recorded, passages.source_class) == ("identified", "derived")
    assert passages.model_dump()["_meta"]["ifc"]["source_class"] == "derived"


@pytest.mark.parametrize("stored", ["", "mirrored"])
async def test_an_earlier_revision_whose_passages_name_no_class_is_read_as_copied(
    now: datetime, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when an earlier revision whose passages store no class, or one Loom does not
    know, names the stored class as it is, so the MCP fence does not reach its passages."""
    _revisions(now, monkeypatch, 60.0, source_class="asserted")
    written = AsyncMock(return_value=[_passage(now, _stamp(now, 60.0), 1, source_class=stored)])
    monkeypatch.setattr(past_store, "passages_of_revision", written)
    passages = await _by_revision(1)
    assert (passages.as_recorded, passages.source_class) == ("identified", "imported")
    assert passages.model_dump()["_meta"]["ifc"]["source_class"] == "imported"


async def test_a_read_that_finds_no_passages_names_only_access_as_todays(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an answer that holds no document, a revision with no passages, names
    the title, description or tags as today's in its block or its summary."""
    _revisions(now, monkeypatch, 60.0, title="Rollback", description="How to roll back.")
    monkeypatch.setattr(past_store, "passages_of_revision", AsyncMock(return_value=[]))
    got = await _by_revision(1)
    block = got.history_coverage
    assert got.found is False and block is not None and block.todays == ["access"]
    assert "title" not in block.summary.lower()


@pytest.mark.parametrize(
    ("asked_ms", "flagged"),
    [(700, False), (200, True)],
    ids=["at or after the delete's stamp", "earlier in the delete's second"],
)
async def test_a_delete_in_the_second_asked_is_flagged_when_the_second_decides(
    now: datetime, monkeypatch: pytest.MonkeyPatch, asked_ms: int, flagged: bool
) -> None:
    """`knowledge.delete` writes the row the read judges: it carries the delete's own
    stamp, in nanoseconds. Fails when a read at or after that stamp lists
    `below_precision` (the stamp says the document was deleted by then), or when a read
    earlier in that second, which only the retirement's second answers, does not."""
    second = now.replace(microsecond=0)
    clock = record_bound_ns(second + timedelta(milliseconds=500)) - 500
    monkeypatch.setattr(documents_store.time, "time_ns", lambda: clock)
    live_row = _head(now, _stamp(now, 3600), revision=1)
    written: list[dict[str, Any]] = []

    async def insert_one(row: Any, **_: Any) -> None:
        written.append(dict(row))

    monkeypatch.setattr(chunks_store, "count_active_for_doc", AsyncMock(return_value=1))
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=live_row))
    monkeypatch.setattr(documents_store, "insert_one", insert_one)
    monkeypatch.setattr(writes, "_retire_late_chunks", AsyncMock(return_value={}))
    monkeypatch.setattr(datasets_store, "forget_published", AsyncMock())
    out = await writes.handle_knowledge_delete(
        KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=URI)
    )
    (row,) = written
    deleted = documents_store._hydrate(row)
    assert out.deleted and deleted.superseded_at is not None and deleted.version == clock

    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=deleted))
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    # The delete retired every ingestion in that second: none is live at a time in it.
    monkeypatch.setattr(past_store, "passages_at", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retired_in_second", AsyncMock(return_value=1))
    got = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(
            org=ORG,
            namespace=NS,
            source_uri=URI,
            known_as_of=second + timedelta(milliseconds=asked_ms),
        )
    )
    assert got.found is False and got.history_coverage is not None
    gaps = {g.reason: g.count for g in got.history_coverage.gaps}
    assert gaps.get("below_precision") == (1 if flagged else None)


@pytest.mark.parametrize(
    ("window_s", "days_ago", "imported", "listed"),
    [
        (7 * 86400, 8, True, True),
        (7 * 86400, 6, True, False),
        (0, 400, True, False),
        (7 * 86400, 8, False, False),
    ],
    ids=[
        "older than the window",
        "inside the window",
        "every version kept",
        "no imported document",
    ],
)
async def test_a_time_older_than_the_purge_window_lists_retention_window(
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    window_s: int,
    days_ago: int,
    imported: bool,
    listed: bool,
) -> None:
    """A version an import replaced after the time asked was live then, and the purge
    deletes it once `knowledge_retired_version_purge_seconds` have passed. Fails when a
    time older than that window is answered with no `retention_window` gap in a
    namespace that holds an imported document, or when the gap is listed for a time
    inside the window, for any time while every version is kept, or in a namespace
    that holds no document of class `imported`."""
    monkeypatch.setattr(past_time.settings, "knowledge_retired_version_purge_seconds", window_s)
    held = AsyncMock(return_value=imported)
    monkeypatch.setattr(past_store, "holds_imported", held)
    asked = past_time._Asked.at(now - timedelta(days=days_ago))
    block = await past_time._coverage(ORG, NS, asked, past_time._Found())
    assert ("retention_window" in [g.reason for g in block.gaps]) is listed
    assert block.complete is not listed
    # The namespace is read only for a time the purge window alone could make incomplete.
    assert held.await_count == (1 if window_s and days_ago > 7 else 0)


@needs_clickhouse
@pytest.mark.parametrize("reader", ["no caller", "shadow reader", "no shadow"])
async def test_a_namespace_holds_imported_while_a_row_of_it_has_the_class(reader: str) -> None:
    """The statement on the real `loom.documents`: a row of class `imported` is found,
    one a later write replaced too until a merge drops it, and another namespace's row
    is not; one stored in a derived shadow alone counts for a reader of its label set,
    and one of a set no reader holds for nobody."""
    insert = (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        " source_class, label_set_id) VALUES "
    )
    ch = LocalCH(
        ddl("documents"),
        insert + f"('{ORG}', '{NS}', 'a.md', 'text', [], 1, 'asserted', 0)",
        insert + f"('{ORG}', 'synced', 'b.md', 'text', [], 1, 'imported', 0)",
        # an import's row a caller's write replaced, not merged yet
        insert + f"('{ORG}', 'both', 'c.md', 'text', [], 1, 'imported', 0)",
        insert + f"('{ORG}', 'both', 'c.md', 'text', [], 2, 'asserted', 0)",
        insert + f"('{ORG}', 'labelled~derived', 'd.md', 'text', [], 1, 'imported', {_READ_SET})",
        insert + f"('{ORG}', 'hidden~derived', 'e.md', 'text', [], 1, 'imported', {_UNHELD_SET})",
    )
    if reader != "no caller":
        _reads_shadow(reader == "shadow reader")
    held = {
        ns: await past_store.holds_imported(ORG, ns, ch=ch)
        for ns in (NS, "synced", "both", "empty", "labelled", "hidden")
    }
    assert held == {
        NS: False,
        "synced": True,
        "both": True,
        "empty": False,
        "labelled": reader == "shadow reader",
        "hidden": False,
    }


# A document stored with a label, in the namespace's derived shadow, and one of the
# namespace that carries a removal: the record of each one's restore carries its label.
_SHADOW, _READ_SET, _REMOVAL = naming.shadow_of(NS), 7, "finance#0:default_label"
# A label set of the derived shadow no reader in these cases holds.
_UNHELD_SET = 8
_LABEL = {
    "namespace": _SHADOW,
    "input_namespaces": ["r1#0"],
    "label_set_id": _READ_SET,
    "reach_removed": [],
}
_REMOVED = {"namespace": NS, "input_namespaces": [], "label_set_id": 0, "reach_removed": [_REMOVAL]}
# Readers of the namespace: one whose scope reads the shadow's label set, one that reads no
# shadow set, one that does not hold the removal, the scope the loader answers when the
# label state cannot be read: no shadow set, and the removals unread; and a request with no
# caller (None), which reads the plain filter.
_READS_SET = LabelScope(targets=(NS,), shadows={_SHADOW: (_READ_SET,)})
_NO_SHADOW = LabelScope(targets=(NS,))
_HIDES_REMOVAL = LabelScope(targets=(NS,), unheld={NS: (_REMOVAL,)})
_UNREAD = LabelScope(targets=(NS,), shadows_unread=True, summary_unread=True)
_READERS = [
    "admits the label",
    "no shadow set",
    "removal unheld",
    "label state unread",
    "no caller",
]


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None) -> None:
    """Every read takes `scope` as the request's label scope; None installs no loader,
    the plain filter a request with no caller reads."""

    held = scope

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert held is not None
        return held

    monkeypatch.setattr(label_scope, "_loader", None if scope is None else load)


def _restored(
    uri: str,
    deleted_at: datetime | None,
    labels: Any = None,
    *,
    restored_version: int = 2000,
) -> str:
    """The record `knowledge.restore` writes of a delete made at `deleted_at`, filed under
    the namespace and undone by the version `restored_version`, with `labels` when the
    document is stored with one, which name the shadow for a document stored there; with
    no `deleted_at`, the record that names no delete time."""
    namespace = NS
    subject = {
        "org": ORG,
        "namespace": namespace,
        "source_uri": uri,
        "revision": 1,
        **({} if deleted_at is None else {"deleted_at": deleted_at.isoformat() + "+00:00"}),
        "restored_version": restored_version,
        **({} if labels is None else {audit_label.FIELD: labels}),
    }
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id)"
        f" VALUES (now64(3), 'knowledge.restore', '{ORG}', '{namespace}', 'human:dana',"
        f" '{json.dumps(subject, sort_keys=True)}', 'r')"
    )


@needs_clickhouse
@pytest.mark.parametrize(
    ("scope", "in_second"),
    [
        (_READS_SET, {"a.md", "b.md", "c.md"}),
        (_NO_SHADOW, {"a.md", "c.md"}),
        (_HIDES_REMOVAL, {"a.md"}),
        (_UNREAD, {"a.md"}),
        (None, {"a.md", "c.md"}),
    ],
    ids=_READERS,
)
async def test_a_restore_counts_below_precision_only_for_a_reader_served_its_record(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None, in_second: set[str]
) -> None:
    """The statement on the real `loom.audit_log`: fails when the restore of a document
    stored with a label counts in `in_second`, the restores a search's `below_precision`
    counts across the namespace, for a reader whose label scope does not admit the
    label, when it does not count for one whose scope does, or when a record whose labels
    cannot be read counts for anyone. Every record of a document stored in the namespace
    still says its document was deleted at the time asked (`absent`), whoever reads it: a
    hit of it is left out. The record of a document stored in the derived shadow is filed
    under the namespace and names the shadow in its label, as `b.md`'s does: fails when it
    is read for a reader who may not read the shadow, or when it is not read, as the
    shadow's, for one who may."""
    _scoped(monkeypatch, scope)
    k_s = utc_now().replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    ch = LocalCH(
        ddl("audit_log"),
        _restored("a.md", k_s),
        _restored("b.md", k_s, [_LABEL]),
        _restored("c.md", k_s, [_REMOVED]),
        _restored("d.md", k_s, _SHADOW),
        _restored("e.md", k_s, [{"label_set_id": _READ_SET}]),
    )
    restores = past_time._Restores(await past_store.restores_after(ORG, NS, 1000, k_s, ch=ch))
    assert restores.in_second == in_second
    shadowed = {(_SHADOW, "b.md")} if scope is _READS_SET else set()
    assert restores.absent == {(NS, uri) for uri in ("a.md", "c.md", "d.md", "e.md")} | shadowed
    assert not restores.cut and not restores.unrecorded


@needs_clickhouse
@pytest.mark.parametrize(
    ("scope", "cut"), [(_READS_SET, True), (_NO_SHADOW, False)], ids=["shadow", "target alone"]
)
async def test_a_restore_read_bounds_only_the_records_of_the_names_it_reads(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, cut: bool
) -> None:
    """The statement on the real `loom.audit_log`, bounded at one record: the records of
    two documents stored in the shadow, filed under the namespace first, then one of the
    namespace's own. Fails when the shadow's records count towards the bound, or take the
    namespace's record's place under it, for a reader of the namespace alone, whose read
    is not cut and still leaves out the namespace's document; or when a reader of the
    shadow, who reads three, is not told its read was cut."""
    _scoped(monkeypatch, scope)
    monkeypatch.setattr(past_store, "RESTORES_BOUND", 1)
    k_s = utc_now().replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    ch = LocalCH(
        ddl("audit_log"),
        _restored("b.md", k_s, [_LABEL]),
        _restored("f.md", k_s, [_LABEL]),
        _restored("a.md", k_s),
    )
    restores = past_time._Restores(await past_store.restores_after(ORG, NS, 1000, k_s, ch=ch))
    assert restores.cut is cut
    if not cut:
        assert restores.absent == {(NS, "a.md")}


@needs_clickhouse
@pytest.mark.parametrize(
    ("scope", "retired"),
    [(_READS_SET, 4), (_NO_SHADOW, 3), (_HIDES_REMOVAL, 1), (_UNREAD, 1), (None, 3)],
    ids=_READERS,
)
async def test_a_retirement_counts_below_precision_only_for_a_reader_served_its_document(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None, retired: int
) -> None:
    """The statement on the real `loom.chunks` and `loom.chunk_supersessions`: fails when
    an ingestion retired in the second asked counts in `below_precision` for a reader the
    request's label condition does not serve it, judged by the retired ingestion's own
    chunks (one of a shadow label set no reader holds among them: the retirement table
    holds no label column, so a count over it alone would learn of every set), when it
    does not count for a reader it serves (a document stored in the shadow, for a reader
    of its label set, among them), or when a retirement whose chunks are gone or stamped
    by an erasure counts for anyone. A retirement in another second counts for none."""
    _scoped(monkeypatch, scope)
    k_s = utc_now().replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("a.md", 10, TODAYS),
        _retired("a.md", 10, TODAYS, k_s),
        _chunk("b.md", 10, TODAYS, namespace=_SHADOW, label_set_id=_READ_SET),
        _retired("b.md", 10, TODAYS, k_s, namespace=_SHADOW),
        _chunk("u.md", 10, TODAYS, namespace=_SHADOW, label_set_id=_UNHELD_SET),
        _retired("u.md", 10, TODAYS, k_s, namespace=_SHADOW),
        _chunk("c.md", 10, TODAYS, reach_removed=(_REMOVAL,)),
        _retired("c.md", 10, TODAYS, k_s),
        # The retired ingestion carries the removal; the live one after it does not.
        _chunk("h.md", 10, TODAYS, reach_removed=(_REMOVAL,)),
        _chunk("h.md", 20, TODAYS),
        _retired("h.md", 10, TODAYS, k_s),
        # No chunk of the retired ingestion is left, or an erasure stamped it.
        _retired("g.md", 10, TODAYS, k_s),
        _chunk("e.md", 10, TODAYS, erased=True),
        _retired("e.md", 10, TODAYS, k_s),
        _chunk("f.md", 10, TODAYS),
        _retired("f.md", 10, TODAYS, k_s + timedelta(seconds=1)),
    )

    async def count(**narrowed: Any) -> int:
        return await past_store.retired_in_second(ORG, NS, k_s, ch=tables, **narrowed)

    assert await count() == retired
    assert await count(besides=["a.md"]) == retired - 1
    assert await count(source_uri="b.md") == int(scope is _READS_SET)
    assert await count(source_uri="u.md") == 0
    assert await count(source_uri="c.md") == int(scope in (_READS_SET, _NO_SHADOW, None))
    assert await count(source_uri="a.md") == 1


# --------------------------------------------------- a search and another embedding model

_UNSEARCHED = (
    "incomplete: documents live then hold passages under another embedding model, "
    "which the search does not read."
)
_CUT = "incomplete: the answer was cut at its bound."


class _Search:
    """`knowledge.search` at a time a day before `now`, its legs finding nothing, over the
    ingestions `unread` stored under the namespace and another embedding model, or over
    the rows of `tables`, where the statements run for real. Each document is live now
    under the namespace, or in its derived shadow alone under the label set `in_shadow`
    names for it, was live then, is unfenced and holds no chunk under today's model unless
    a case says otherwise: one of `deleted` was deleted since, its head a tombstone read
    only by a read of deleted heads, and one of `empty` holds no row. `heads_read` lists
    the addresses of each read of heads under the namespace, `shadow_heads_read` of each
    under its shadow, and `own_writes` whether each was read as an own write. `postgres`
    reads under the Postgres authority, with ClickHouse holding what the namespace
    committed."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        now: datetime,
        tables: LocalCH | None = None,
        *,
        postgres: bool = False,
    ) -> None:
        self.at = now - timedelta(days=1)
        self.k = record_bound_ns(self.at)
        self.unread: list[tuple[str, int]] = []
        self.deleted: set[str] = set()
        self.empty: set[str] = set()
        self.in_shadow: dict[str, int] = {}
        # The addresses whose ingestion holds a chunk under today's model too.
        self.read_by_legs: set[str] = set()
        self.asked: list[tuple[list[str], dict[str, Any], int]] = []
        self.judged: list[list[str]] = []
        self.heads_read: list[list[str]] = []
        self.shadow_heads_read: list[list[str]] = []
        self.own_writes: list[bool] = []
        embedder = SimpleNamespace(model_name=TODAYS, embed=AsyncMock(return_value=[0.0]))

        async def resolve(input: KnowledgeSearchInput) -> SimpleNamespace:
            return SimpleNamespace(input=input)

        monkeypatch.setattr(live, "resolve_search", resolve)
        monkeypatch.setattr(live, "_rerank_endpoint", lambda _input: "")
        monkeypatch.setattr(past_time, "get_embedder", lambda: embedder)
        monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[]))
        monkeypatch.setattr(documents_store, "head_reach", self.head_reach)
        monkeypatch.setattr(past_time.pg, "enabled", lambda: postgres)

        @asynccontextmanager
        async def published(*_: Any, **__: Any) -> AsyncIterator[None]:
            yield

        monkeypatch.setattr(past_time.pg_validation, "published_reads", published)
        if tables is None:
            monkeypatch.setattr(past_time, "_default_client", lambda: None)
            monkeypatch.setattr(past_store, "other_model_ingestions", self.other_model_ingestions)
            monkeypatch.setattr(past_store, "ingestions_at", self.ingestions_at)
        else:
            for module in (past_time, past_store):
                monkeypatch.setattr(module, "_default_client", lambda: tables)
            # clickhouse-local answers a write time as text, which the fence does not read.
            monkeypatch.setattr(past_time, "_fenced", AsyncMock(return_value=False))

    async def other_model_ingestions(
        self, where: list[str], params: dict[str, Any], *, limit: int, **_: Any
    ) -> list[tuple[str, int]]:
        self.asked.append((where, params, limit))
        return self.unread[:limit]

    async def ingestions_at(
        self,
        org: str,
        namespace: str,
        model: str,
        uris: list[str],
        *_: Any,
        gone: list[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        assert model == TODAYS  # the model the legs read
        self.judged.append(uris)
        row = {"user_id": "-", "ingested_at": self.at}
        return [
            {
                **row,
                "source_uri": u,
                "doc_version": v,
                "newest": v,
                "read_by_legs": int(u in self.read_by_legs),
            }
            for u, v in self.unread
            if u in uris and (NS, u) not in gone
        ]

    async def head_reach(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        *,
        deleted: bool = False,
        own_write: bool = True,
        **_: Any,
    ) -> dict[str, dict[str, Any]]:
        shadow = naming.is_shadow(namespace)
        (self.shadow_heads_read if shadow else self.heads_read).append(uris)
        self.own_writes.append(own_write)
        return {
            u: {
                "source_uri": u,
                "version": self.k + 1,
                "superseded_at": self.at + timedelta(hours=1) if u in self.deleted else None,
                "namespace": namespace,
                "revision": 2,
                "label_set_id": self.in_shadow.get(u, 0),
                "input_namespaces": [],
                "reach_removed": [],
            }
            for u in uris
            if u not in self.empty
            and (deleted or u not in self.deleted)
            and (u in self.in_shadow) is shadow
        }

    async def run(self, **filters: Any) -> KnowledgeSearchOutput:
        return await past_time.search_past(
            KnowledgeSearchInput(
                org=ORG, namespace=NS, query="tide tables", known_as_of=self.at, **filters
            )
        )


def _block(out: KnowledgeSearchOutput) -> tuple[list[tuple[str, int | None]], str]:
    """The gaps of a search's block and the part of its sentence that states them."""
    assert out.results == [] and out.coverage is not None
    stated = out.coverage.summary.split(": ", 1)[1].split(" Only this namespace", 1)[0]
    return [(g.reason, g.count) for g in out.coverage.gaps], stated


async def test_a_search_lists_cut_for_a_document_it_could_return_under_another_model(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search at a past time that left out a document live then, whose
    passages are stored under another embedding model, answers a complete block, states
    the gap in the words of a read cut at its bound, or names or counts the document."""
    world = _Search(monkeypatch, now)
    world.unread = [(URI, world.k - 5)]
    out = await world.run(uri_prefix=["notes/"])
    assert _block(out) == ([("cut", None)], _UNSEARCHED)
    assert out.coverage is not None and out.coverage.complete is False
    assert URI not in out.model_dump_json()
    # The statement is asked for the chunks the legs do not read, inside the request's
    # filters, and its one address is judged.
    ((where, params, limit),) = world.asked
    assert "embedding_model != {model:String}" in where
    # Its retirements are those of the models it reads: none in a one-model namespace.
    assert any("embedding_model != {model:String} AND superseded_at <=" in term for term in where)
    assert "(startsWith(source_uri, {pfx0:String}))" in where
    assert (params["model"], params["pfx0"], params["k"]) == (TODAYS, "notes/", world.k)
    assert limit == past_store.UNREAD_BOUND + 1
    assert world.judged == [[URI]]


async def test_a_search_at_a_past_time_reranks_under_the_org_it_addresses(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rerank of a search at a past time is not given the org the search
    addresses, which builtin:local takes its turn at the process's one inference under."""

    class _Reranked(Exception):
        pass

    orgs: list[str] = []

    async def rerank(_endpoint: str, _query: str, hits: Any, _pool: int, *, org: str) -> Any:
        orgs.append(org)
        raise _Reranked  # what follows the rerank is not this case's

    world = _Search(monkeypatch, now)
    two = [SimpleNamespace(score=1.0, similarity=1.0), SimpleNamespace(score=0.5, similarity=0.5)]
    monkeypatch.setattr(live, "_rerank_endpoint", lambda _input: "builtin:local")
    monkeypatch.setattr(live, "_as_search_hits", lambda _rows, *, literal: list(two))
    monkeypatch.setattr(live, "_rerank", rerank)
    with pytest.raises(_Reranked):
        await world.run()
    assert orgs == [ORG]


async def test_a_search_with_nothing_under_another_model_reads_no_more(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search whose namespace holds nothing under another model lists a
    gap, or reads a head or an ingestion for the check."""
    world = _Search(monkeypatch, now)
    out = await world.run()
    assert _block(out) == ([], "complete from 1970-01-01.")
    assert len(world.asked) == 1 and (world.judged, world.heads_read) == ([], [])


async def test_a_search_names_how_its_vector_leg_ranked_the_namespace(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search at a past time answers without the reason its vector leg did
    not read the namespace's graph."""
    from server.knowledge.app import vector_index_read

    world = _Search(monkeypatch, now)

    async def ranked(*_: Any) -> list[ChunkHit]:
        leg = vector_index_read.LegPlan(NS, "exact", "version_resolved")
        vector_index_read.record(vector_index_read.Plan((leg,)))
        return []

    monkeypatch.setattr(past_time, "_ranked_at", ranked)
    out = await world.run()

    assert out.vector_methods == ["brute_force"]
    assert [(s.namespace, s.reason) for s in out.vector_index_skipped] == [(NS, "version_resolved")]


async def test_a_search_block_names_no_description(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the block of a search at a past time names the description among
    today's or gives the documents kind another reason than every statement of it: a
    hit carries no description."""
    out = await _Search(monkeypatch, now).run()
    assert out.coverage is not None and "description" not in out.coverage.todays
    assert out.coverage.kinds[0].reason == KIND_LEVELS["documents"][1]


@pytest.mark.parametrize(
    "case", ["deleted since", "withheld", "absent then", "fenced", "read by the legs"]
)
async def test_a_document_the_search_would_not_return_lists_no_gap(
    now: datetime, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when an ingestion under another model lists `cut` although the search left
    no hit of its document out: a document deleted since, a copy of a source nobody
    verified within the bound, a document a restore's record says was deleted at the
    time asked, one an unfinished erasure may cover, and an ingestion with a chunk under
    today's model too, which the legs read."""
    world = _Search(monkeypatch, now)
    uri = withhold(ORG, NS) if case == "withheld" else URI
    world.unread = [(uri, world.k - 5)]
    if case == "deleted since":
        world.deleted = {uri}
    if case == "read by the legs":
        world.read_by_legs = {uri}
    if case == "absent then":
        absent = {
            "namespace": NS,
            "source_uri": uri,
            "absent": 1,
            "in_second": 0,
            "unrecorded": 0,
            "records": 1,
        }
        monkeypatch.setattr(past_store, "restores_after", AsyncMock(return_value=[absent]))
    if case == "fenced":
        erasure = {"scope_type": "namespace", "scope_value": NS}
        monkeypatch.setattr(
            past_time.ledger_reads, "unfinished_reaching", AsyncMock(return_value=[erasure])
        )
    out = await world.run()
    assert _block(out) == ([], "complete from 1970-01-01.")
    assert out.coverage is not None and out.coverage.complete is True
    if case == "withheld":  # left out before any read of it
        assert (world.heads_read, world.judged) == ([], [])


@pytest.mark.parametrize("why", ["deleted since", "read by the legs"])
async def test_more_unread_ingestions_than_one_read_judges_is_a_read_cut_at_its_bound(
    now: datetime, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Fails when a search that judged a full read of ingestions under another model,
    kept none and left more unjudged answers a complete block, or says a document was
    left out, which it does not know. The ingestions it does not keep are of documents
    deleted since, or hold a chunk under today's model too: those take a place among
    the ones judged."""
    world = _Search(monkeypatch, now)
    world.unread = [(f"gone/{n:04d}.md", world.k - 5) for n in range(past_store.UNREAD_BOUND + 1)]
    dropped = world.deleted if why == "deleted since" else world.read_by_legs
    dropped.update(uri for uri, _version in world.unread)
    assert _block(await world.run()) == ([("cut", None)], _CUT)
    # The one past the bound is not judged, and a kept one decides whatever follows.
    assert sum(len(uris) for uris in world.heads_read) == past_store.UNREAD_BOUND
    dropped.discard(world.unread[0][0])
    assert _block(await world.run()) == ([("cut", None)], _UNSEARCHED)


async def test_a_kept_ingestion_ends_the_judging_at_its_step(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search goes on judging ingestions under another model after one of
    them is kept, or judges more than one step's worth in one read."""
    world = _Search(monkeypatch, now)
    world.unread = [(f"kept/{n:04d}.md", world.k - 5) for n in range(past_store.UNREAD_BOUND)]
    first_step = [uri for uri, _version in world.unread[: past_store.UNREAD_STEP]]
    assert _block(await world.run()) == ([("cut", None)], _UNSEARCHED)
    assert world.heads_read == [first_step]
    assert world.judged == [first_step]
    # A kept one in the second step ends the judging there.
    world.heads_read.clear()
    world.deleted = set(first_step)
    assert _block(await world.run()) == ([("cut", None)], _UNSEARCHED)
    assert [len(uris) for uris in world.heads_read] == [past_store.UNREAD_STEP] * 2


def _chunk(
    uri: str,
    version: int,
    model: str,
    *,
    org: str = ORG,
    namespace: str = NS,
    tags: str = "[]",
    content: str = "text",
    reach_removed: tuple[str, ...] = (),
    label_set_id: int = 0,
    erased: bool = False,
    revision: int = 0,
    written: datetime | None = None,
) -> str:
    """One embedded chunk of `uri` written at the stamp `version` under `model`, carrying
    the removal entries `reach_removed` and the label set `label_set_id`, with `erased`
    the stamp of an erasure, recording `revision` when it is not 0, and written at the
    second `written`, or when it is inserted."""
    metadata = json.dumps({"revision": revision}) if revision else "{}"
    at = "now()" if written is None else f"toDateTime('{written:%Y-%m-%d %H:%M:%S}', 'UTC')"
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx, "
        "doc_version, content, tags, embedding_dim, embedding, reach_removed, label_set_id, "
        f"doc_superseded_at, chunk_metadata, ingested_at) VALUES ('{org}', '{namespace}', "
        f"'{model}', '{uri}', 0, {version}, '{content}', {tags}, 3072, "
        f"arrayWithConstant(3072, toBFloat16(0.1)), {list(reach_removed)}, {label_set_id}, "
        f"{'now()' if erased else 'NULL'}, '{metadata}', {at})"
    )


def _retired(uri: str, version: int, model: str, at: datetime, *, namespace: str = NS) -> str:
    """The retirement of the ingestion of `uri` at the stamp `version` under `model`, filed
    under `namespace` at the second `at`."""
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('{ORG}', '{namespace}', '{model}', '{uri}', "
        f"{version}, toDateTime('{at:%Y-%m-%d %H:%M:%S}', 'UTC'))"
    )


@needs_clickhouse
@pytest.mark.parametrize(
    ("filters", "left_out"),
    [
        ({}, True),
        ({"uri_prefix": ["other/"]}, True),
        ({"uri_prefix": ["docs/"]}, False),
        ({"tags": ["harbour"]}, False),
        ({"tags": ["ledger"]}, True),
    ],
    ids=["no filter", "its prefix", "another prefix", "a tag it lacks", "its tag"],
)
async def test_a_filter_that_excludes_the_document_under_another_model_lists_no_gap(
    now: datetime, monkeypatch: pytest.MonkeyPatch, filters: dict[str, Any], left_out: bool
) -> None:
    """The statements on the real tables. Under `other/`, one document has its passages
    of the time asked under the earlier model, and one has an ingestion live then under
    each model, which counts as both are served. Under `docs/` are documents under
    today's model, and under the earlier one a document of another org, one of another
    namespace, one retired by the time asked and one written after it. Fails when a
    search whose filters exclude the documents in `other/` lists `cut`, when one whose
    filters admit them does not, or when any document under `docs/` counts."""
    at = now - timedelta(days=1)
    written = record_bound_ns(at) - 5
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("other/ledger.md", written, EARLIER, tags="['ledger']"),
        _chunk("other/both.md", written - 1, EARLIER, tags="['ledger']"),
        _chunk("other/both.md", written, TODAYS, tags="['ledger']"),
        _chunk("docs/tides.md", written, TODAYS, tags="['harbour']"),
        _chunk("docs/pilots.md", written, TODAYS, tags="['harbour', 'ledger']"),
        _chunk("docs/elsewhere.md", written, EARLIER, org="globex", tags="['ledger']"),
        _chunk("docs/other-space.md", written, EARLIER, namespace="other", tags="['ledger']"),
        _chunk("docs/retired.md", written, EARLIER, tags="['ledger']"),
        _retired("docs/retired.md", written, EARLIER, at - timedelta(hours=1)),
        _chunk("docs/later.md", written + 10, EARLIER, tags="['ledger']"),
    )
    world = _Search(monkeypatch, now, tables)
    assert _block(await world.run(**filters)) == (
        ([("cut", None)], _UNSEARCHED) if left_out else ([], "complete from 1970-01-01.")
    )
    # Only the two documents are ever judged, and only when the filters admit them.
    assert world.heads_read == ([["other/both.md", "other/ledger.md"]] if left_out else [])


_MOVED = "other/moved.md"
_COMPLETE: tuple[list[tuple[str, int | None]], str] = ([], "complete from 1970-01-01.")
_LEFT_OUT: tuple[list[tuple[str, int | None]], str] = ([("cut", None)], _UNSEARCHED)


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    ("beside", "clickhouse", "postgres"),
    [
        ([], _COMPLETE, _COMPLETE),
        ([("other/ledger.md", 0, EARLIER, "live")], _LEFT_OUT, _LEFT_OUT),
        ([(_MOVED, 0, TODAYS, "retired")], _LEFT_OUT, _LEFT_OUT),
        ([(_MOVED, -1, EARLIER, "live")], _LEFT_OUT, _COMPLETE),
        ([(_MOVED, 1, EARLIER, "live")], _LEFT_OUT, _LEFT_OUT),
        ([(_MOVED, -1, TODAYS, "live")], _COMPLETE, _COMPLETE),
    ],
    ids=[
        "alone",
        "beside a document the legs do not read",
        "its chunk under today's model retired by then",
        "the newest, beside an older one under the earlier model alone",
        "beside a newer one under the earlier model alone",
        "the newest, beside an older one under today's model",
    ],
)
async def test_an_ingestion_the_legs_read_too_is_not_one_the_search_left_out(
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    beside: list[tuple[str, int, str, str]],
    clickhouse: tuple[list[tuple[str, int | None]], str],
    postgres: tuple[list[tuple[str, int | None]], str],
) -> None:
    """The statements on the real tables. One ingestion holds chunks under today's model
    and under the earlier one, as a move writes them; each case sets one more row beside
    it: a chunk at a stamp before or after it, or the retirement of its chunk under
    today's model an hour before the time asked. Fails when a search lists `cut` for
    the ingestion while its legs read it, or lists none for one they do not read: one
    whose chunk under today's model was retired by then, and one under the earlier
    model alone, which under the Postgres authority counts only when it is the
    document's newest. Fails too when the document read at that time, under the
    Postgres authority, serves another ingestion than the newest."""
    at = now - timedelta(days=1)
    k = record_bound_ns(at)
    written = k - 5
    rows = [
        _retired(uri, written, model, at - timedelta(hours=1))
        if state == "retired"
        else _chunk(uri, written + offset, model)
        for uri, offset, model, state in beside
    ]
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(_MOVED, written, EARLIER),
        _chunk(_MOVED, written, TODAYS),
        *rows,
    )
    world = _Search(monkeypatch, now, tables, postgres=authority == "postgres")
    assert _block(await world.run()) == (postgres if authority == "postgres" else clickhouse)
    if beside != [(_MOVED, -1, TODAYS, "live")]:
        return
    # The document read at that time: the newer ingestion alone under the Postgres
    # authority, both under the ClickHouse authority.
    head = DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=_MOVED,
        doc_id="doc-2",
        content="text",
        version=k + 10,
        ingested_at=now,
        revision=3,
    )
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=head))
    got = await past_time._get_at(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=_MOVED, known_as_of=at),
        past_time._Asked.at(at),
    )
    assert got.passages is not None
    assert [p.doc_version for p in got.passages] == (
        [written] if authority == "postgres" else [written - 1, written]
    )


# ------------------------------------------- a document read and another embedding model


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    ("ingestions", "both", "newest"),
    [
        ([(10, TODAYS, "old"), (5, EARLIER, "new")], ["old", "new"], ["new"]),
        ([(10, EARLIER, "old"), (5, TODAYS, "new")], ["old", "new"], ["new"]),
        ([(10, TODAYS, "old"), (5, TODAYS, "new")], ["old", "new"], ["new"]),
        ([(5, EARLIER, "new")], ["new"], ["new"]),
        ([(5, TODAYS, "new"), (5, EARLIER, "copy")], ["new"], ["new"]),
        # With no chunk under today's model, the model whose name sorts last is read.
        ([(5, "model-third", "new"), (5, EARLIER, "copy")], ["new"], ["new"]),
    ],
    ids=[
        "the newer under another model",
        "the older under another model",
        "both under today's model",
        "one ingestion under another model",
        "one ingestion under both models",
        "one ingestion under two other models",
    ],
)
async def test_a_document_read_serves_each_ingestion_live_then_whatever_its_model(
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    ingestions: list[tuple[int, str, str]],
    both: list[str],
    newest: list[str],
) -> None:
    """The statement on the real tables, for a document written again since the time
    asked. Each ingestion is written `ago` stamps before that time and is live then.
    Beside them sit an ingestion retired by then, one written after it, and one an
    erasure stamped, which is under another model and newer than those served. Fails
    when `knowledge.get` at that time returns anything of the stamped ingestion, leaves
    out an ingestion live then because its passages are stored under another embedding
    model than today's, serves an ingestion twice that has chunks under two models, or,
    under the Postgres authority, serves an older ingestion than the newest live then."""
    at = now - timedelta(days=1)
    k = record_bound_ns(at)
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        *[_chunk(URI, k - ago, model, content=text) for ago, model, text in ingestions],
        # Retired after the time asked, so live then.
        *[_retired(URI, k - ago, model, at + timedelta(hours=1)) for ago, model, _ in ingestions],
        _chunk(URI, k - 20, TODAYS, content="retired by then"),
        _retired(URI, k - 20, TODAYS, at - timedelta(hours=1)),
        _chunk(URI, k + 10, TODAYS, content="written after"),
        _chunk("notes/other.md", k - 1, EARLIER, content="another document"),
        # Newer than every ingestion served, and stamped as an erasure stamps a chunk.
        _chunk(URI, k - 1, EARLIER, content="erased"),
        "ALTER TABLE loom.chunks UPDATE doc_superseded_at = now() "
        f"WHERE doc_version = {k - 1} AND source_uri = '{URI}' "
        "SETTINGS mutations_sync = 2",
    )
    monkeypatch.setattr(past_store, "_default_client", lambda: tables)
    monkeypatch.setattr(past_time.pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    # clickhouse-local answers a write time as text, which the fence does not read.
    monkeypatch.setattr(past_time, "_fenced", AsyncMock(return_value=False))
    head = _head(now, k + 10, revision=3)
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=head))
    got = await past_time._get_at(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, known_as_of=at),
        past_time._Asked.at(at),
    )
    assert (got.found, got.as_recorded) == (True, "identified") and got.passages is not None
    served = newest if authority == "postgres" else both
    assert [p.content for p in got.passages] == served
    assert got.doc_version == k - min(ago for ago, _model, _text in ingestions)
    assert got.history_coverage is not None and got.history_coverage.gaps == [
        g for g in got.history_coverage.gaps if g.reason == "todays"
    ]


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_search_and_a_document_read_agree_on_the_ingestions_live_then(
    now: datetime, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The statements on the real tables, for a document with two ingestions live at the
    time asked: the older under today's embedding model, which the search legs rank a
    hit of, and the newer under another. Fails when the search serves a hit of an
    ingestion the document read at the same time does not serve. Under the Postgres
    authority the newest ingestion stands for the document whatever its model: the hit
    of the older one leaves and the newer one is what the search left out. Under the
    ClickHouse authority both are served, so the hit stays beside the same gap."""
    from server.knowledge.app import hit_documents

    at = now - timedelta(days=1)
    k = record_bound_ns(at)
    old, new = k - 10, k - 5
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(URI, old, TODAYS, content="old"),
        _chunk(URI, new, EARLIER, content="new"),
        *[_retired(URI, v, m, at + timedelta(hours=1)) for v, m in ((old, TODAYS), (new, EARLIER))],
    )
    postgres = authority == "postgres"
    world = _Search(monkeypatch, now, tables, postgres=postgres)
    monkeypatch.setattr(hit_documents, "fill", AsyncMock())
    monkeypatch.setattr(
        documents_store, "get_one", AsyncMock(return_value=_head(now, k + 10, revision=3))
    )
    got = await past_time._get_at(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, known_as_of=at),
        past_time._Asked.at(at),
    )
    assert got.passages is not None
    read = sorted({p.doc_version for p in got.passages})
    assert read == ([new] if postgres else [old, new])

    hit = ChunkHit(NS, URI, 0, "old", [], 0.1, doc_version=old)
    monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[hit]))
    out = await world.run()
    assert out.coverage is not None
    assert [h.doc_version for h in out.results] == ([] if postgres else [old])
    assert ("cut", None) in [(g.reason, g.count) for g in out.coverage.gaps]
    assert _UNSEARCHED.removeprefix("incomplete: ").removesuffix(".") in out.coverage.summary


@needs_clickhouse
@pytest.mark.parametrize("newest_only", [False, True], ids=["clickhouse", "postgres"])
async def test_an_ingestion_the_label_condition_hides_is_never_replaced_by_an_older_one(
    now: datetime, newest_only: bool
) -> None:
    """The statements on the real tables, for two documents with two ingestions each live
    at the time asked: one whose newer ingestion carries a removal entry the reader does
    not hold, and one whose older ingestion does. Fails when the document read at that
    time or the search's ingestions serve the older ingestion of the first in place of the
    hidden one, serve the hidden older ingestion of the second, or change anything for a
    reader who holds the entry."""
    entry, other = "r#0:default_label", "notes/older.md"
    asked = past_time._Asked.at(now - timedelta(days=1))
    old, new = asked.k - 10, asked.k - 5
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(URI, old, TODAYS, content="old"),
        _chunk(URI, new, TODAYS, content="new", reach_removed=(entry,)),
        _chunk(other, old, TODAYS, content="old", reach_removed=(entry,)),
        _chunk(other, new, TODAYS, content="new"),
    )

    def reader(*unheld: str) -> None:
        async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return LabelScope(targets=targets, unheld={NS: unheld} if unheld else {})

        label_scope.install(loader)

    async def read(uri: str) -> list[str]:
        rows = await past_store.passages_at(
            ORG, NS, TODAYS, uri, asked.k, asked.k_s, newest_only=newest_only, ch=tables
        )
        return [str(r["content"]) for r in rows]

    async def ingestions() -> list[tuple[str, int, int]]:
        rows = await past_store.ingestions_at(
            ORG, NS, TODAYS, [URI, other], asked.k, asked.k_s, ch=tables
        )
        return sorted((str(r["source_uri"]), int(r["doc_version"]), int(r["newest"])) for r in rows)

    reader(entry)
    assert await read(URI) == []
    assert await read(other) == ["new"]
    assert await ingestions() == [(other, new, new)]
    reader()
    both = ["new"] if newest_only else ["old", "new"]
    assert await read(URI) == both and await read(other) == both
    assert await ingestions() == [
        (other, old, new),
        (other, new, new),
        (URI, old, new),
        (URI, new, new),
    ]


# ------------------------------------------- a document stored in the derived shadow

_SHADOWED, _IN_SECOND = "notes/shadowed.md", "notes/in-second.md"


def _reads_shadow(shadow: bool) -> None:
    """Install a label scope that reads each target and, with `shadow`, the label set
    `_READ_SET` of its derived shadow, never `_UNHELD_SET`, having loaded both."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = [naming.shadow_of(t) for t in targets or ()] if shadow else []
        return LabelScope(
            targets=targets,
            shadows={name: (_READ_SET,) for name in names},
            loaded={name: frozenset({_READ_SET, _UNHELD_SET}) for name in names},
        )

    label_scope.install(loader)


def _in_shadow(
    uri: str,
    version: int,
    model: str = TODAYS,
    content: str = "text",
    *,
    label_set_id: int = _READ_SET,
    of: str = NS,
) -> str:
    """`_chunk` of `uri` stored in the derived shadow of `of` under the label set
    `label_set_id`, the readable one unless a case says otherwise."""
    return _chunk(
        uri,
        version,
        model,
        namespace=naming.shadow_of(of),
        content=content,
        label_set_id=label_set_id,
    )


@needs_clickhouse
@pytest.mark.parametrize("newest_only", [False, True], ids=["clickhouse", "postgres"])
async def test_a_shadow_ingestion_retired_by_then_is_not_read_as_live(newest_only: bool) -> None:
    """The statements on the real tables, for a reader of the namespace's derived shadow.
    One document has an ingestion under the namespace live at the time asked and a newer
    one in the shadow retired an hour before it; another document's shadow ingestion is
    live then, and a third's was retired in the second asked. Each retirement is filed
    under the shadow's name, as a delete or a write of the address files it. Fails when
    the document read or the search's ingestions read a shadow ingestion retired by then
    as live, or leave out the one live then; when the document's retirements miss one
    filed under the shadow; when the count of documents retired in the second asked
    misses the shadow's; or when a reader who may not read the shadow reads any of it,
    its retirements in the second asked among them."""
    asked = past_time._Asked.at(utc_now() - timedelta(days=1))
    at, k = asked.k_s, asked.k
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(URI, k - 10, TODAYS, content="kept"),
        _in_shadow(URI, k - 5, content="retired"),
        _retired(URI, k - 5, TODAYS, at - timedelta(hours=1), namespace=_SHADOW),
        _in_shadow(_SHADOWED, k - 5, content="shadowed"),
        _retired(_SHADOWED, k - 5, TODAYS, at + timedelta(hours=1), namespace=_SHADOW),
        _in_shadow(_IN_SECOND, k - 5, content="retired in the second"),
        _retired(_IN_SECOND, k - 5, TODAYS, at, namespace=_SHADOW),
    )
    uris = [URI, _SHADOWED, _IN_SECOND]

    async def read(uri: str) -> list[str]:
        rows = await past_store.passages_at(
            ORG, NS, TODAYS, uri, k, at, newest_only=newest_only, ch=tables
        )
        return [str(r["content"]) for r in rows]

    async def ingestions() -> list[tuple[str, int, int]]:
        rows = await past_store.ingestions_at(ORG, NS, TODAYS, uris, k, at, ch=tables)
        return sorted((str(r["source_uri"]), int(r["doc_version"]), int(r["newest"])) for r in rows)

    async def retired() -> list[tuple[str, int]]:
        return sorted(await past_store.retirements(ORG, NS, uris, ch=tables))

    async def in_second(uri: str = "") -> int:
        return await past_store.retired_in_second(ORG, NS, at, source_uri=uri, ch=tables)

    _reads_shadow(True)
    assert await read(URI) == ["kept"]
    assert await read(_SHADOWED) == ["shadowed"]
    assert await read(_IN_SECOND) == []
    assert await ingestions() == [(URI, k - 10, k - 10), (_SHADOWED, k - 5, k - 5)]
    assert await retired() == [(_IN_SECOND, k - 5), (URI, k - 5), (_SHADOWED, k - 5)]
    assert (await in_second(), await in_second(_IN_SECOND), await in_second(URI)) == (1, 1, 0)
    _reads_shadow(False)
    assert await read(URI) == ["kept"]
    assert await read(_SHADOWED) == [] and await read(_IN_SECOND) == []
    assert await ingestions() == [(URI, k - 10, k - 10)]
    assert await retired() == []
    assert (await in_second(), await in_second(_IN_SECOND)) == (0, 0)


def _audiences(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audience labels read from stub reach settings: no namespace restricted, granted to
    the public or to everyone, or labelled by its settings, so a namespace reads `members`
    and its derived shadow `labelled`."""
    from server.auth import audience_label, namespace_labels, reach

    places = SimpleNamespace(
        restricted_set=AsyncMock(return_value=frozenset()),
        config_classification=lambda org, namespace: "standard",
    )
    monkeypatch.setattr(audience_label, "directory", lambda: places)
    monkeypatch.setattr(reach, "audience_reads", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(namespace_labels, "labelled_names", AsyncMock(return_value=frozenset()))


def _seen(got: KnowledgeGetOutput) -> tuple[Any, str | None, bool, list[tuple[str, int | None]]]:
    """What a past-time answer serves: its passages' text, its audience label, whether it
    is marked restored since, and the gaps of its block."""
    assert got.history_coverage is not None
    texts = None if got.passages is None else [p.content for p in got.passages]
    gaps = [(g.reason, g.count) for g in got.history_coverage.gaps]
    return texts, got.audience_label, bool(got.restored_since), gaps


# The statement the `now` fixture stands a stub in for.
_RESTORES_AFTER = past_store.restores_after


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_restore_leaves_out_the_ingestions_stored_under_the_name_its_label_names(
    now: datetime, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The statements on the real tables, at three addresses that each hold an ingestion
    under the namespace and a newer one in its derived shadow, both live at the time
    asked by their chunks, under today's head stored under the namespace. At `URI` the
    namespace's document was deleted an hour before that time and restored since, at
    `_SHADOWED` the shadow's, and at `_IN_SECOND` the namespace's in the second asked: a
    restore removes the delete's retirement rows, so only its record, filed under the
    namespace with the name the document is stored under in its label, says that document
    was deleted then. At `URI` and `_SHADOWED` a restore that recorded no delete time, and
    so names no label, is a record of the namespace's document too.
    Fails when, for a reader of the shadow, `knowledge.get` or the search's judging of its
    hits serves the ingestion of the document deleted then or leaves out the one under the
    other name, live then; when an answer that serves the shadow's passages carries the
    namespace's audience label, or is marked restored since by the namespace's record;
    when one that serves the namespace's is not so marked; when the delete in the second
    asked is not flagged on the answer that serves the other name's passages; and when a
    reader who may not read the shadow is served anything of it."""
    asked = past_time._Asked.at(now - timedelta(days=1))
    k, deleted = asked.k, asked.k_s - timedelta(hours=1)
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("audit_log"),
        _chunk(URI, k - 10, TODAYS, content="deleted then"),
        _in_shadow(URI, k - 5, content="shadowed"),
        _restored(URI, deleted, restored_version=k + 100),
        _restored(URI, None, restored_version=k + 100),
        _chunk(_SHADOWED, k - 10, TODAYS, content="kept"),
        _in_shadow(_SHADOWED, k - 5, content="deleted then"),
        _restored(_SHADOWED, deleted, [_LABEL], restored_version=k + 100),
        _restored(_SHADOWED, None, restored_version=k + 100),
        _chunk(_IN_SECOND, k - 10, TODAYS, content="deleted in the second"),
        _in_shadow(_IN_SECOND, k - 5, content="shadowed too"),
        _restored(_IN_SECOND, asked.k_s, restored_version=k + 100),
    )
    world = _Search(monkeypatch, now, tables, postgres=authority == "postgres")
    monkeypatch.setattr(past_store, "restores_after", _RESTORES_AFTER)
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    monkeypatch.setattr(document_reads.field_masking, "mask_document", AsyncMock())
    _audiences(monkeypatch)
    head = _head(now, k + 100, revision=3)

    async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow:
        return head.model_copy(update={"source_uri": uri})

    monkeypatch.setattr(documents_store, "get_one", get_one)

    async def read(uri: str) -> tuple[Any, str | None, bool, list[tuple[str, int | None]]]:
        return _seen(
            await document_reads.handle_knowledge_get(
                KnowledgeGetInput(org=ORG, namespace=NS, source_uri=uri, known_as_of=world.at)
            )
        )

    async def judged() -> list[tuple[str, int]]:
        hits = [
            ChunkHit(name, uri, 0, "text", [], 0.1, doc_version=k - ago)
            for uri in (URI, _SHADOWED, _IN_SECOND)
            for name, ago in ((NS, 10), (_SHADOW, 5))
        ]
        search = KnowledgeSearchInput(org=ORG, namespace=NS, query="q", known_as_of=world.at)
        restores = await past_time._Restores.after(ORG, NS, asked)
        kept, _heads = await past_time._kept(search, asked, TODAYS, hits, restores)
        return sorted((h.source_uri, h.doc_version) for h in kept)

    todays = ("todays", 1)
    flagged = ("below_precision", 1)
    _reads_shadow(True)
    assert await read(URI) == (["shadowed"], "labelled", False, [todays])
    assert await read(_SHADOWED) == (["kept"], "members", True, [("not_recorded", 1), todays])
    assert await read(_IN_SECOND) == (["shadowed too"], "labelled", False, [flagged, todays])
    assert await judged() == [(_IN_SECOND, k - 5), (URI, k - 5), (_SHADOWED, k - 10)]
    _reads_shadow(False)
    assert await read(URI) == (None, "unknown", False, [])
    assert await read(_SHADOWED) == (["kept"], "members", True, [("not_recorded", 1), todays])
    assert await read(_IN_SECOND) == (None, "unknown", False, [flagged])
    assert await judged() == [(_SHADOWED, k - 10)]


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_document_stored_in_the_shadow_alone_is_read_at_a_past_time_by_its_reader(
    now: datetime, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The statements on the real tables for the chunks, beside heads stored in the
    namespace's derived shadow alone: `_SHADOWED`, of the set its reader holds, written
    again since the time asked; `still`, of that set, unchanged since; `hidden`, of a set
    no reader holds; and an address that holds nothing. Fails when `knowledge.get` at that
    time answers `found: false` for the document its reader may read (the earlier
    ingestion's passages, or the row unchanged since whole), serves anything of the
    hidden one or anything to a reader who may not read the shadow, reads the heads of
    the hidden document and of the empty address under other names than each other,
    leaves the answer's audience label and masking to the namespace's name rather than
    the shadow's, where the document is stored, or serves no label view of its head."""
    from server.knowledge.app import field_masking

    asked = past_time._Asked.at(now - timedelta(days=1))
    k = asked.k
    still, hidden, empty = "notes/still.md", "notes/hidden.md", "notes/empty.md"
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _in_shadow(_SHADOWED, k - 10, content="then"),
        _retired(_SHADOWED, k - 10, TODAYS, asked.k_s + timedelta(hours=1), namespace=_SHADOW),
        _in_shadow(_SHADOWED, k + 10, content="now"),
        _in_shadow(still, k - 20, content="still"),
        _in_shadow(hidden, k - 10, content="hidden", label_set_id=_UNHELD_SET),
    )
    _Search(monkeypatch, now, tables, postgres=authority == "postgres")
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))

    def stored(uri: str, version: int, label_set_id: int, content: str) -> DocumentRow:
        return DocumentRow(
            org=ORG,
            namespace=_SHADOW,
            source_uri=uri,
            doc_id=uri,
            content=content,
            version=version,
            ingested_at=now,
            revision=2,
            label_set_id=label_set_id,
            input_namespaces=["r1#0"],
            reach_removed=[],
        )

    heads = {
        _SHADOWED: stored(_SHADOWED, k + 10, _READ_SET, "now"),
        still: stored(still, k - 20, _READ_SET, "still"),
        hidden: stored(hidden, k - 10, _UNHELD_SET, "hidden"),
    }
    read_heads: list[tuple[str, str]] = []

    async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow | None:
        read_heads.append((ns, uri))
        return heads.get(uri) if ns == _SHADOW else None

    monkeypatch.setattr(documents_store, "get_one", get_one)
    _audiences(monkeypatch)
    masked: list[tuple[str, str]] = []
    labels: list[tuple[str | None, list[str] | None]] = []

    async def mask_document(org: str, output: Any, item: tuple[str, str]) -> None:
        masked.append(item)

    monkeypatch.setattr(field_masking, "mask_document", mask_document)

    async def read(uri: str) -> tuple[bool, list[str] | str | None, list[tuple[str, str]]]:
        read_heads.clear()
        got = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(
                org=ORG, namespace=NS, source_uri=uri, known_as_of=now - timedelta(days=1)
            )
        )
        if got.found:
            labels.append((got.audience_label, got.label and got.label.namespaces))
        text = got.content if got.passages is None else [p.content for p in got.passages]
        return got.found, text, sorted(read_heads)

    both = [(NS, empty), (_SHADOW, empty)]
    _reads_shadow(True)
    assert await read(_SHADOWED) == (True, ["then"], [(NS, _SHADOWED), (_SHADOW, _SHADOWED)])
    assert await read(still) == (True, "still", [(NS, still), (_SHADOW, still)])
    assert masked == [(_SHADOW, _SHADOWED), (_SHADOW, still)]
    assert labels == [("labelled", ["r1"]), ("labelled", ["r1"])]
    found, text, names = await read(hidden)
    assert (found, text, [ns for ns, _uri in names]) == (False, None, [NS, _SHADOW])
    assert await read(empty) == (False, None, both)
    _reads_shadow(False)
    # Today's head is read as a read that keeps deleted documents reads it: under both
    # names in an org that may hold a labelled row, whatever the scope reads.
    assert await read(_SHADOWED) == (False, None, [(NS, _SHADOWED), (_SHADOW, _SHADOWED)])
    assert await read(still) == (False, None, [(NS, still), (_SHADOW, still)])


@pytest.mark.parametrize("shadow", [True, False], ids=["holder", "not a holder"])
async def test_a_search_at_a_past_time_serves_a_document_stored_in_the_shadow_alone(
    now: datetime, monkeypatch: pytest.MonkeyPatch, shadow: bool
) -> None:
    """The legs find a passage, live at the time asked, at one address a search: of
    `_SHADOWED`, stored in the namespace's derived shadow alone under the set its reader
    holds; of `hidden`, stored there under a set no reader holds; of `empty`, which holds
    no head; of `gone`, stored under the namespace and deleted since; and of `plain`,
    stored under the namespace. A restore that recorded no delete time is filed under the
    namespace at `_SHADOWED` and at `plain`. Fails when a reader of the set is not served
    `_SHADOWED`'s hit, judged by its head in the shadow, or `plain`'s; when anything of
    `hidden`, `empty` or `gone` is served, or of the shadow to a reader who may not read
    it; when the heads of `hidden` and `empty` are read under other names than each
    other's; or when the restore filed under the namespace marks the shadow's hit restored
    since, or leaves `plain`'s unmarked; or when a head is read as an own write, outside
    the search's own consistency."""
    from server.knowledge.app import hit_documents

    world = _Search(monkeypatch, now)
    hidden, empty, plain = "notes/hidden.md", "notes/empty.md", "notes/plain.md"
    gone = "notes/gone.md"
    world.in_shadow = {_SHADOWED: _READ_SET, hidden: _UNHELD_SET}
    world.empty, world.deleted = {empty}, {gone}
    restore = {"namespace": NS, "labels": "", "absent": 0, "in_second": 0, "unrecorded": 1}
    monkeypatch.setattr(
        past_store,
        "restores_after",
        AsyncMock(
            return_value=[restore | {"source_uri": u, "records": 2} for u in (_SHADOWED, plain)]
        ),
    )
    monkeypatch.setattr(hit_documents, "fill", AsyncMock())
    _reads_shadow(shadow)

    async def search(uri: str) -> tuple[list[tuple[str, bool]], list[list[str]], list[list[str]]]:
        world.unread, world.read_by_legs = [(uri, world.k - 5)], {uri}
        world.heads_read.clear()
        world.shadow_heads_read.clear()
        name = NS if uri in (plain, gone) else _SHADOW
        hit = ChunkHit(
            name,
            uri,
            0,
            f"text of {uri}",
            [],
            0.1,
            doc_version=world.k - 5,
            label_set_id=world.in_shadow.get(uri, _READ_SET if name == _SHADOW else 0),
            reach_removed=(),
        )
        monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[hit]))
        out = await world.run(collapse_sections=False)
        served = [(h.source_uri, bool(h.restored_since)) for h in out.results]
        return served, list(world.heads_read), list(world.shadow_heads_read)

    def names_read(uri: str) -> tuple[list[list[str]], list[list[str]]]:
        reads = [[uri], [uri]]  # the hits judged, and the ingestions under another model
        return reads, reads if shadow else []

    assert await search(_SHADOWED) == (
        [(_SHADOWED, False)] if shadow else [],
        *names_read(_SHADOWED),
    )
    assert await search(hidden) == ([], *names_read(hidden))
    assert await search(empty) == ([], *names_read(empty))
    assert await search(gone) == ([], *names_read(gone))
    assert await search(plain) == ([(plain, True)], *names_read(plain))
    # Every head is read at the search's own consistency, never as an own write.
    assert set(world.own_writes) == {False}


def _page_row(ns: str, uri: str, title: str) -> dict[str, Any]:
    """The row a page of search hits reads of the live document `uri` stored under `ns`."""
    return {
        "namespace": ns,
        "source_uri": uri,
        "title": title,
        "source_link": "",
        "source_modified_at": "",
        "actor": "",
        "metadata": "{}",
        "version": 1,
        "content_sha256": "",
        "tags": [],
        "format": "",
        "source_class": "asserted",
        "protected_by": "",
        "revision": 2,
        "hidden_json": "",
        "hidden_visible": (),
    }


async def test_a_search_hit_in_the_shadow_is_read_from_its_stored_document(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search at a past time whose legs find a passage of `_SHADOWED`, stored in the
    namespace's derived shadow alone under the set its reader holds. The shadow's document
    has a title and holds a value of a class the caller does not read; the page's document
    fields are read as a search reads them (`hit_documents.fill`). Fails when the hit is
    read as the namespace's document: labelled `members` rather than `labelled`, the
    value left in its text, or no title."""
    from server.core.field_classes import Declaration
    from tests.unit._field_class_world import classed_world

    world = _Search(monkeypatch, now)
    world.in_shadow = {_SHADOWED: _READ_SET}
    world.unread, world.read_by_legs = [(_SHADOWED, world.k - 5)], {_SHADOWED}
    hit = ChunkHit(
        _SHADOW,
        _SHADOWED,
        0,
        "Called by ACME-7 today.",
        [],
        0.1,
        doc_version=world.k - 5,
        label_set_id=_READ_SET,
        reach_removed=(),
    )
    monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[hit]))
    stored = {(_SHADOW, _SHADOWED): _page_row(_SHADOW, _SHADOWED, "Shadowed plan")}

    async def page_documents(org: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        return [stored[key] for key in keys if key in stored]

    monkeypatch.setattr(documents_store, "page_documents", page_documents)
    classed = classed_world(
        monkeypatch, [Declaration(NS, "customer", "customer_id", "facet:plans/customer")]
    )
    classed.value(_SHADOWED, "ACME-7", ns=_SHADOW)
    _audiences(monkeypatch)
    _reads_shadow(True)
    out = await world.run(collapse_sections=False)
    [served] = out.results
    assert (served.audience_label, served.title) == ("labelled", "Shadowed plan")
    assert "Called by" in served.content and "ACME-7" not in served.content


async def test_the_ingestions_under_another_model_note_no_head_they_judge(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search at a past time whose legs find nothing judges an ingestion under another
    model of `_SHADOWED`, stored in the shadow alone under the set its reader holds. No
    head that judging reads is served. Fails when it notes that labelled head for the
    request's audit rows, which marks the request as one that touched a labelled row."""
    world = _Search(monkeypatch, now)
    world.in_shadow = {_SHADOWED: _READ_SET}
    world.unread = [(_SHADOWED, world.k - 5)]
    _reads_shadow(True)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await world.run()
    assert world.shadow_heads_read == [[_SHADOWED]]  # the judging read the labelled head
    assert (work.labelled_noted, work.row_labels) == (False, {})


async def test_a_hidden_head_under_a_capped_shadow_costs_what_an_empty_address_does(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search at a past time under a label scope whose loader read the shadow short (a
    capped shadow, its loaded sets lacking `_UNHELD_SET`) judges the hit the legs find and
    an ingestion under another model of one address: `hidden`, stored in the shadow alone
    under that set, or `empty`, which holds no head. Fails when the two answers differ in
    anything, their coverage blocks included, or in the rows noted for the request's
    audit rows, when anything of either is served, or when the hidden head sends a
    statement the empty address does not, such as a read of its label set by id, whose
    failure would refuse the search."""
    from server.auth import namespace_labels
    from server.knowledge.app import hit_documents

    world = _Search(monkeypatch, now)
    hidden, empty = "notes/hidden.md", "notes/empty.md"
    world.in_shadow = {hidden: _UNHELD_SET}
    world.empty = {empty}
    monkeypatch.setattr(hit_documents, "fill", AsyncMock())
    capped = LabelScope(
        targets=(NS,),
        shadows={_SHADOW: (_READ_SET,)},
        capped=frozenset({_SHADOW}),
        loaded={_SHADOW: frozenset({_READ_SET})},
    )
    _scoped(monkeypatch, capped)
    sets_read: list[str] = []

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        sets_read.append(shadow)
        return {}

    monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)

    async def search(uri: str) -> tuple[tuple[int, int, int], dict[str, Any], Any]:
        world.unread, world.read_by_legs = [(uri, world.k - 5)], {uri}
        world.heads_read.clear()
        world.shadow_heads_read.clear()
        sets_read.clear()
        hit = ChunkHit(
            _SHADOW,
            uri,
            0,
            f"text of {uri}",
            [],
            0.1,
            doc_version=world.k - 5,
            label_set_id=_UNHELD_SET,
            reach_removed=(),
        )
        monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[hit]))
        work = request_work.RequestWork()
        with request_work.bind(work):
            out = await world.run(collapse_sections=False)
        assert out.results == []
        reads = len(world.heads_read), len(world.shadow_heads_read), len(sets_read)
        return reads, out.model_dump(), (work.labelled_noted, work.row_labels)

    (hidden_reads, hidden_answer, hidden_noted) = await search(hidden)
    (empty_reads, empty_answer, empty_noted) = await search(empty)
    # Heads under the namespace and its shadow, for the hits and the other model's
    # ingestions, and no label set read by id.
    assert hidden_reads == empty_reads == (2, 2, 0)
    assert hidden_answer == empty_answer
    assert hidden_noted == empty_noted == (False, {})


async def test_the_passages_a_run_was_served_and_a_past_time_read_judge_one_head(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At `_SHADOWED` the namespace holds a delete's tombstone, as a labelled write leaves
    one when it stores the document in the shadow, and the shadow holds the live document
    under a set its reader does not hold. A read at a past time judges the document by
    the row the address is judged by, the live one in the shadow, which outranks the
    tombstone (`source_claims.judged_head`): this reader is served no head, so the
    document answers as never stored, at every time, and so must the read of a run's
    served passages. A reader of the set is served the live head in both. Fails when the
    two judge the address by different heads, serve this reader the tombstone's passages,
    or name a live revision it cannot read; or when either reads a head as an own write,
    outside its own consistency."""
    deleted = now.replace(tzinfo=None)
    base = {"org": ORG, "source_uri": _SHADOWED, "doc_id": "d", "content": "", "revision": 2}
    base |= {"ingested_at": deleted, "reach_removed": []}
    heads = {
        NS: base
        | {"namespace": NS, "version": 20, "superseded_at": deleted}
        | {"label_set_id": 0, "input_namespaces": []},
        _SHADOW: base
        | {"namespace": _SHADOW, "version": 10, "superseded_at": None}
        | {"label_set_id": _UNHELD_SET, "input_namespaces": ["r1#0"]},
    }
    own_writes: list[bool] = []

    async def newest(
        org: str,
        ns: str,
        uris: list[str],
        deleted: bool,
        ch: Any = None,
        columns: Any = (),
        own_write: bool = False,
    ) -> dict[str, dict[str, Any]]:
        own_writes.append(own_write)
        row = heads[ns]
        return (
            {_SHADOWED: row} if _SHADOWED in uris and (deleted or not row["superseded_at"]) else {}
        )

    async def passages_named(
        org: str, ns: str, passages: list[tuple[str, int, int]], *_: Any, **__: Any
    ) -> list[dict[str, Any]]:
        row = {"content": "then", "named": 1, "user_id": "-", "ingested_at": deleted}
        return [
            row | {"source_uri": uri, "doc_version": v, "chunk_idx": idx, "namespace": NS}
            for uri, v, idx in passages
            if (uri, v, idx) == (_SHADOWED, 5, 0)
        ]

    monkeypatch.setattr(documents_store, "_newest", newest)
    monkeypatch.setattr(past_store, "passages_named", passages_named)
    monkeypatch.setattr(past_store, "retirements", AsyncMock(return_value={}))
    _reads_shadow(True)
    assert await past_time._head(ORG, NS, _SHADOWED) is None
    read = await past_time.passages_as_served(ORG, NS, {_SHADOWED: [(5, 0)]})
    assert (read.text, read.live) == ({}, {})
    heads[_SHADOW]["label_set_id"] = _READ_SET
    head = await past_time._head(ORG, NS, _SHADOWED)
    assert head is not None and (head.namespace, head.version) == (_SHADOW, 10)
    read = await past_time.passages_as_served(ORG, NS, {_SHADOWED: [(5, 0)]})
    assert (read.text, read.live) == ({(_SHADOWED, 5, 0): "then"}, {_SHADOWED: (2, 10)})
    assert own_writes and not any(own_writes)


async def test_an_answer_names_no_ingestion_whose_every_passage_the_original_hid(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the ClickHouse authority two ingestions are live at the time asked, under a
    head stored under the namespace: the namespace's, and a newer one in its derived
    shadow whose every passage the original hid. A restore that recorded no delete time
    is filed under the shadow. Fails when the answer, which serves the namespace's
    passage alone, names the shadow's ingestion (its stamp, revision, write time or
    class), carries the shadow's audience label, or is marked restored since."""
    from server.knowledge.app import field_masking

    k = record_bound_ns(now - timedelta(days=1))
    head = _head(now, record_bound_ns(now), revision=3)
    earlier = now - timedelta(days=2)

    async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow | None:
        return head if ns == NS else None

    hidden = _passage(now, k - 5, 2, source_class="derived") | {
        "namespace": _SHADOW,
        "label_set_id": _READ_SET,
        "hidden": 1,
        "hidden_reason": "hidden_slide",
    }
    shown = _passage(earlier, k - 10, 1) | {"content": "shown"}
    restore = {"namespace": _SHADOW, "source_uri": URI, "labels": "", "absent": 0}
    restore |= {"in_second": 0, "unrecorded": 1, "records": 1}
    monkeypatch.setattr(documents_store, "get_one", get_one)
    monkeypatch.setattr(past_store, "passages_at", AsyncMock(return_value=[hidden, shown]))
    monkeypatch.setattr(past_store, "restores_after", AsyncMock(return_value=[restore]))
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    monkeypatch.setattr(field_masking, "mask_document", AsyncMock())
    _audiences(monkeypatch)
    _reads_shadow(True)
    got = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(
            org=ORG, namespace=NS, source_uri=URI, known_as_of=now - timedelta(days=1)
        )
    )
    assert got.passages is not None
    assert ([p.content for p in got.passages], got.hidden_omitted) == (["shown"], 1)
    assert (got.doc_version, got.revision, got.ingested_at) == (k - 10, 1, earlier)
    assert (got.source_class, got.audience_label, got.restored_since) == (
        "asserted",
        "members",
        False,
    )


@pytest.mark.parametrize("names", [(_SHADOW, NS), (NS,)], ids=["both names", "namespace"])
async def test_each_passage_is_labelled_and_masked_for_the_name_it_is_stored_under(
    now: datetime, monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]
) -> None:
    """A read at a past time under the ClickHouse authority, whose head is stored under
    the namespace, serves an ingestion of the namespace live then and, in one case, a
    newer one in its derived shadow live then too. The shadow's item holds a value of a
    class the caller does not read; the namespace's holds none. Fails when an answer that
    serves a passage stored in the shadow carries the namespace's audience label rather
    than the shadow's narrower one, or one that serves the namespace's alone carries the
    shadow's; or when a passage is masked by another item than the one stored where its
    chunk is: the shadow's value left in its passage, or masked in the namespace's."""
    from server.core.field_classes import Declaration
    from tests.unit._field_class_world import classed_world

    k = record_bound_ns(now - timedelta(days=1))
    head = _head(now, record_bound_ns(now), revision=3)

    async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow | None:
        return head if ns == NS else None

    def passage(ns: str, version: int, content: str) -> dict[str, Any]:
        label = _READ_SET if naming.is_shadow(ns) else 0
        return _passage(now, version, 2) | {
            "namespace": ns,
            "label_set_id": label,
            "content": content,
        }

    texts = {_SHADOW: "Called by ACME-7.", NS: "ACME-7 called again."}
    rows = [passage(ns, k - 5 * (i + 1), texts[ns]) for i, ns in enumerate(names)]
    monkeypatch.setattr(documents_store, "get_one", get_one)
    monkeypatch.setattr(past_store, "passages_at", AsyncMock(return_value=rows))
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    classed = classed_world(
        monkeypatch, [Declaration(NS, "customer", "customer_id", "facet:plans/customer")]
    )
    classed.value(URI, "ACME-7", ns=_SHADOW)
    _audiences(monkeypatch)
    _reads_shadow(True)
    got = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(
            org=ORG, namespace=NS, source_uri=URI, known_as_of=now - timedelta(days=1)
        )
    )
    assert got.passages is not None
    served = {p.doc_version: p.content for p in got.passages}
    masked = {row["namespace"]: "ACME-7" not in served[row["doc_version"]] for row in rows}
    assert masked == {ns: naming.is_shadow(ns) for ns in names}
    assert got.audience_label == ("labelled" if _SHADOW in names else "members")


@needs_clickhouse
@pytest.mark.parametrize(
    ("retired_at", "block"),
    [(timedelta(hours=-1), _COMPLETE), (timedelta(hours=1), _LEFT_OUT)],
    ids=["retired by then", "retired since"],
)
async def test_a_search_judges_a_shadow_ingestion_by_the_retirements_of_the_shadow(
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    retired_at: timedelta,
    block: tuple[list[tuple[str, int | None]], str],
) -> None:
    """The statements on the real tables, for a reader of the namespace's derived shadow:
    a document's ingestion in the shadow, stored under another embedding model than the
    legs read, retired an hour before or after the time asked, its retirement filed under
    the shadow's name. Fails when the search lists `cut` for the ingestion retired by
    then, or lists none for the one live then."""
    at = now - timedelta(days=1)
    written = record_bound_ns(at) - 5
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _in_shadow(_SHADOWED, written, EARLIER),
        _retired(_SHADOWED, written, EARLIER, at + retired_at, namespace=_SHADOW),
    )
    world = _Search(monkeypatch, now, tables)
    _reads_shadow(True)
    assert _block(await world.run()) == block


@needs_clickhouse
async def test_where_the_history_starts_counts_the_shadow_ingestions_the_reader_reads() -> None:
    """The statement on the real tables: where a document read's history starts, the
    oldest stored ingestion the reader's label condition admits under the namespace and
    its derived shadow. One namespace holds an ingestion newer than its shadow's readable
    one, beside an older one of a set the reader does not hold; another holds none of its
    own, only a readable one in its shadow. Fails when the start leaves out the readable
    shadow ingestion (the block would list `before_retained_history` for a time the
    answer is served from), counts the one of the unread set, or counts the shadow for a
    reader who may not read it."""
    k = record_bound_ns(utc_now() - timedelta(days=1))
    empty = "empty"
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        _chunk(URI, k - 5, TODAYS),
        _in_shadow(URI, k - 50),
        _in_shadow(URI, k - 100, label_set_id=_UNHELD_SET),
        _in_shadow(URI, k - 30, of=empty),
    )

    async def starts() -> tuple[int, int]:
        return (
            await past_store.retained_from(ORG, NS, ch=tables),
            await past_store.retained_from(ORG, empty, ch=tables),
        )

    _reads_shadow(True)
    assert await starts() == (k - 50, k - 30)
    _reads_shadow(False)
    assert await starts() == (k - 5, 0)


@needs_clickhouse
@pytest.mark.parametrize(
    ("scope", "oldest"),
    [(_HIDES_REMOVAL, 5), (_NO_SHADOW, 100), (None, 100)],
    ids=["removal unheld", "holds the removal", "no caller"],
)
async def test_where_the_history_starts_leaves_out_the_chunks_a_removal_hides(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None, oldest: int
) -> None:
    """The statement on the real tables: the namespace's oldest ingestion carries a
    removal entry and a newer one carries none. Fails when the history of a reader who
    does not hold the removal starts at the ingestion it hides (the block would date the
    answer from a chunk the reader is never served), or when a reader who holds it, or a
    request with no caller, does not start at that ingestion."""
    _scoped(monkeypatch, scope)
    k = record_bound_ns(utc_now() - timedelta(days=1))
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        _chunk(URI, k - 100, TODAYS, reach_removed=(_REMOVAL,)),
        _chunk(URI, k - 5, TODAYS),
    )
    assert await past_store.retained_from(ORG, NS, ch=tables) == k - oldest


def _shadow_revisions(tmp_path: Path, k: int, at: datetime) -> KeptCH:
    """A document's ingestions on the real tables: one under the namespace and one in its
    derived shadow retired at `at`, the namespace's filed under its name and the shadow's
    under the shadow's, one in the shadow live, and one of a shadow set the reader does
    not hold, retired too."""
    return KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(URI, k - 30, TODAYS),
        _retired(URI, k - 30, TODAYS, at),
        _in_shadow(URI, k - 20),
        _retired(URI, k - 20, TODAYS, at, namespace=_SHADOW),
        _in_shadow(URI, k - 10),
        _in_shadow(URI, k - 5, label_set_id=_UNHELD_SET),
        _retired(URI, k - 5, TODAYS, at, namespace=_SHADOW),
    )


@needs_clickhouse
async def test_an_inspect_report_dates_a_shadow_ingestions_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.inspect`'s revisions, on the real tables, for a reader of one label set
    of the namespace's derived shadow (`_shadow_revisions`), of the document stored there,
    the namespace's own ingestion included as the history it left there. Fails when the
    shadow ingestion retired under the shadow's name reads as live, or when the ingestion
    of the set the reader does not hold is listed. A reader of no set of the shadow is
    listed none of the shadow's ingestions."""
    from server.knowledge.api.models_inspect import InspectDocument, KnowledgeInspectInput
    from server.knowledge.app import inspect as ki
    from server.knowledge.domain.serving import StoredName

    k = record_bound_ns(utc_now() - timedelta(days=1))
    at = (utc_now() - timedelta(hours=1)).replace(microsecond=0, tzinfo=None)
    tables = _shadow_revisions(tmp_path, k, at)
    monkeypatch.setattr(past_store, "_default_client", lambda: tables)
    monkeypatch.setattr(ki.document_drafts, "published_notes", AsyncMock(return_value={}))
    monkeypatch.setattr(ki.store, "head_notes", AsyncMock(return_value={}))
    retired = at.replace(tzinfo=UTC)

    async def revisions(
        stored_in: str, names: dict[str, StoredName]
    ) -> list[tuple[int, datetime | None]]:
        report = ki._Inspect(KnowledgeInspectInput(org=ORG, namespace=NS))
        doc = InspectDocument.model_construct(source_uri=URI)
        doc._stored_in = stored_in
        await report.revisions([doc], {URI: names})
        assert not report.skipped and doc.revisions is not None
        return [(r.doc_version, r.retired_at) for r in doc.revisions]

    # The document moved to the shadow, which holds it live; the namespace holds its
    # deleted row.
    moved = StoredName(live=False, kept=False)
    _reads_shadow(True)
    assert await revisions(_SHADOW, {NS: moved, _SHADOW: StoredName(True, False)}) == [
        (k - 10, None),
        (k - 20, retired),
        (k - 30, retired),
    ]
    # A reader of no set of the shadow reads the namespace's deleted row alone.
    _reads_shadow(False)
    assert await revisions(NS, {NS: moved}) == [(k - 30, retired)]


@needs_clickhouse
async def test_passages_as_served_date_a_shadow_ingestions_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The passages a run was served, as the run-reliance read takes them, on the real
    tables, for a reader of one label set of the namespace's derived shadow
    (`_shadow_revisions`), with receipts naming each shadow ingestion. Fails when the
    shadow ingestion retired under the shadow's name has no retirement, when the
    ingestion of the set the reader does not hold is stored or dated, or when a stored
    ingestion is not named by the shadow it is stored in, which its text is masked for."""
    k = record_bound_ns(utc_now() - timedelta(days=1))
    at = (utc_now() - timedelta(hours=1)).replace(microsecond=0, tzinfo=None)
    tables = _shadow_revisions(tmp_path, k, at)
    monkeypatch.setattr(past_store, "_default_client", lambda: tables)
    head = {"source_uri": URI, "version": k + 1, "superseded_at": None, "namespace": NS}
    head |= {"revision": 4, "label_set_id": 0, "input_namespaces": [], "reach_removed": []}

    async def head_reach(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        return {URI: head} if ns == NS else {}

    monkeypatch.setattr(documents_store, "head_reach", head_reach)
    monkeypatch.setattr(past_time, "_fenced", AsyncMock(return_value=False))
    _reads_shadow(True)
    named = {URI: [(k - 20, 0), (k - 10, 0), (k - 5, 0)]}
    read = await past_time.passages_as_served(ORG, NS, named)
    assert sorted(read.stored) == [(URI, k - 20), (URI, k - 10)]
    assert read.retired == {(URI, k - 20): at}
    assert read.stored_in == {(URI, k - 20): _SHADOW, (URI, k - 10): _SHADOW}


# ---------------------------------------------- another person's kept revision of a document

# A person's kept set in the namespace's derived shadow. A kept revision of the shared
# document lies there at the document's address, live beside the shared one: a kept write
# retires nothing. The reader reads the shadow's labelled set `_READ_SET` and not the kept
# set; its holder reads both. Each has loaded every set of the shadow, or, past
# `SETS_READ_MAX`, the sets before the cut (`capped`), the kept set among them. Under
# ClickHouse's label-set store a capped shadow's sets are judged in SQL by what the
# reader holds (`admit`: `r1#0`, and the person entry of `r` or of `p`, the kept set's
# holder); under the Postgres memory authority the loader builds no `admit`.
_KEPT_SET, _KEPT_ENTRY = 9, "user:p#kept"
_KEPT_READER = LabelScope(
    targets=(NS,),
    shadows={_SHADOW: (_READ_SET,)},
    loaded={_SHADOW: frozenset({_READ_SET, _UNHELD_SET, _KEPT_SET})},
    kept={_SHADOW: frozenset({_KEPT_SET})},
)
_KEPT_HOLDER = replace(_KEPT_READER, shadows={_SHADOW: (_READ_SET, _KEPT_SET)})
_CAPPED_READER = LabelScope(
    targets=(NS,),
    shadows={_SHADOW: (_READ_SET,)},
    capped=frozenset({_SHADOW}),
    org=ORG,
    admit=label_scope.AdmitContext(allowed=frozenset({"r1#0"}), reader="r"),
    loaded={_SHADOW: frozenset({_READ_SET, _KEPT_SET})},
    kept={_SHADOW: frozenset({_KEPT_SET})},
)
_CAPPED_HOLDER = replace(
    _CAPPED_READER,
    shadows={_SHADOW: (_READ_SET, _KEPT_SET)},
    admit=label_scope.AdmitContext(allowed=frozenset({"r1#0"}), reader="p"),
)
_LOADED_WHOLE, _CAPPED = "loaded whole", "capped"


class _KeptScopes(NamedTuple):
    """The scopes the loader builds for a shadow loaded whole or capped under one
    authority: the reader's, the holder's, and the reader's where its copy of the sets
    lacks the kept set (`unloaded`): one a namespace that never held it builds, and one
    built from a copy loaded before the set was stored, or cut before it."""

    reader: LabelScope
    holder: LabelScope
    unloaded: LabelScope


def _kept_scopes(authority: str, shadow: str) -> _KeptScopes:
    if shadow == _LOADED_WHOLE:
        reader, holder = _KEPT_READER, _KEPT_HOLDER
        loaded = frozenset({_READ_SET, _UNHELD_SET})
    else:
        reader, holder = _CAPPED_READER, _CAPPED_HOLDER
        if authority == "postgres":
            reader, holder = replace(reader, admit=None), replace(holder, admit=None)
        loaded = frozenset({_READ_SET})
    return _KeptScopes(reader, holder, replace(reader, loaded={_SHADOW: loaded}, kept={}))


# The reads the `now` fixture stubs, which these cases run for real.
_REAL_READS = {
    "restores_after": past_store.restores_after,
    "retirements": past_store.retirements,
    "retired_in_second": past_store.retired_in_second,
    "retained_from": past_store.retained_from,
}


class _Sent(RecordedCH):
    """A `RecordedCH` that also records `query_one`'s statements, and refuses a parameter
    longer than one form field carries (`FIELD_BYTES`), as ClickHouse refuses one past its
    `http_max_field_value_size`."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        for name, value in (params or {}).items():
            assert len(format_bind_value(value).encode()) <= FIELD_BYTES, name
        return await super().query_all(sql, params, **kw)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None

    @property
    def sent(self) -> list[tuple[str, dict[str, Any]]]:
        """Each statement sent, and its parameters."""
        return [(sql, params) for sql, params, _rows in self.answers]


def _label_set(label_set_id: int, *entries: str, item_set_id: int = 0) -> str:
    """The row of one label set of the derived shadow, holding `entries`."""
    return (
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces, "
        f"item_set_id) VALUES ('{ORG}', '{_SHADOW}', {label_set_id}, {list(entries)}, "
        f"{item_set_id})"
    )


def _kept_world(
    asked: past_time._Asked,
    *,
    kept: bool,
    label_set_id: int = _KEPT_SET,
    entries: tuple[str, ...] = (_KEPT_ENTRY,),
    item_set_id: int = 0,
) -> _Sent:
    """The shared document at `URI` under the namespace: its first revision, live at the
    time asked and retired an hour after it by the second, written since; with `kept`, a
    revision in the derived shadow under `label_set_id`, holding `entries` and the item
    set `item_set_id`, newer than the first and live then, which records revision 1 too: a
    write numbers its revision from the head under the name it is stored in. The shadow
    holds `_READ_SET` either way."""
    k, at = asked.k, asked.k_s
    rows = [
        _chunk(URI, k - 10, TODAYS, content="shared then", revision=1, written=at),
        _retired(URI, k - 10, TODAYS, at + timedelta(hours=1)),
        _chunk(URI, k + 100, TODAYS, content="shared now", revision=2, written=at),
        _label_set(_READ_SET, "r1#0"),
    ]
    if kept:
        rows.append(
            _chunk(
                URI,
                k - 5,
                TODAYS,
                namespace=_SHADOW,
                content="kept then",
                label_set_id=label_set_id,
                revision=1,
                written=at,
            )
        )
        rows.append(_label_set(label_set_id, *entries, item_set_id=item_set_id))
    return _Sent(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("audit_log"),
        ddl("label_sets"),
        *rows,
    )


async def _read_then(
    tables: _Sent, asked: past_time._Asked, *, newest_only: bool = False
) -> tuple[list[str], list[str], list[int]]:
    """What the store's reads serve of `URI` at the time asked, by revision 1, and of its
    ingestions then: the passages' texts and the ingestions' stamps."""
    at = await past_store.passages_at(
        ORG, NS, TODAYS, URI, asked.k, asked.k_s, newest_only=newest_only, ch=tables
    )
    by_revision = await past_store.passages_of_revision(ORG, NS, TODAYS, URI, 1, ch=tables)
    ingestions = await past_store.ingestions_at(
        ORG, NS, TODAYS, [URI], asked.k, asked.k_s, ch=tables
    )
    return (
        [r["content"] for r in at],
        [r["content"] for r in by_revision],
        sorted(int(r["doc_version"]) for r in ingestions),
    )


def _less_kept_ids(sent: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    """Each statement and its parameters but the ids of the kept sets it binds."""
    return [
        (sql, {n: v for n, v in params.items() if not n.startswith("uk_sets")})
        for sql, params in sent
    ]


@needs_clickhouse
@pytest.mark.parametrize("shadow", [_LOADED_WHOLE, _CAPPED])
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_another_persons_kept_revision_decides_no_document_read_at_a_past_time(
    now: datetime, monkeypatch: pytest.MonkeyPatch, authority: str, shadow: str
) -> None:
    """The statements on the real tables. A person's kept revision of the shared document
    at `URI`, newer than the shared revision live at the time asked, is live then beside
    it. A reader of the derived shadow's labelled set who does not read the kept set reads
    the document then (`known_as_of`), by revision 1, which both record, and searches,
    its legs finding the shared revision's passage, under the scope the loader builds for
    the authority with the shadow's sets loaded whole or capped. Fails when an answer
    differs from that of a namespace that never held the kept revision, or a statement the
    reads send or a parameter other than the kept ids bound: the kept revision, which the
    reader cannot read, taken as the document's newest, so the read finds nothing and the
    search drops the hit. Fails too when the holder of the kept set is not served the kept
    revision, or when a kept set the reader's copy of the sets lacks is not judged as the
    documented residual says: left out under ClickHouse's label-set store, whose subquery
    reads the sets, and hiding the document where the term binds the ids it holds."""
    from server.knowledge.app import hit_documents

    scopes = _kept_scopes(authority, shadow)
    asked = past_time._Asked.at(now - timedelta(days=1))
    k = asked.k
    shared = {"source_uri": URI, "version": k + 100, "superseded_at": None, "namespace": NS}
    shared |= {"revision": 2, "label_set_id": 0, "input_namespaces": [], "reach_removed": []}
    kept_head = shared | {"version": k - 5, "namespace": _SHADOW, "revision": 1}
    kept_head |= {"label_set_id": _KEPT_SET, "input_namespaces": [_KEPT_ENTRY]}

    async def served(
        scope: LabelScope, *, kept: bool, hits: list[ChunkHit]
    ) -> tuple[list[Any], list[tuple[str, dict[str, Any]]]]:
        tables = _kept_world(asked, kept=kept)
        world = _Search(monkeypatch, now, tables, postgres=authority == "postgres")
        for name, read in _REAL_READS.items():
            monkeypatch.setattr(past_store, name, read)
        heads = {NS: shared, **({_SHADOW: kept_head} if kept else {})}

        async def head_reach(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
            return {URI: heads[ns]} if ns in heads and URI in uris else {}

        async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow | None:
            head = heads.get(ns)
            if head is None:
                return None
            return DocumentRow(org=ORG, doc_id="doc-1", content="text", ingested_at=now, **head)

        monkeypatch.setattr(documents_store, "head_reach", head_reach)
        monkeypatch.setattr(documents_store, "get_one", get_one)
        monkeypatch.setattr(document_reads.field_masking, "mask_document", AsyncMock())
        monkeypatch.setattr(hit_documents, "fill", AsyncMock())
        monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=hits))
        _audiences(monkeypatch)
        _scoped(monkeypatch, scope)
        at = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, known_as_of=world.at)
        )
        by_revision = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, revision=1)
        )
        found = await world.run(collapse_sections=False)
        return [at, by_revision, found], tables.sent

    def texts(answers: list[Any]) -> tuple[Any, Any, list[int]]:
        at, by_revision, found = answers
        return (
            at.passages and [p.content for p in at.passages],
            by_revision.passages and [p.content for p in by_revision.passages],
            sorted(int(hit.doc_version) for hit in found.results),
        )

    shared_hit = ChunkHit(NS, URI, 0, "shared then", [], 0.2, doc_version=k - 10)
    with_kept, sent_with = await served(scopes.reader, kept=True, hits=[shared_hit])
    without, sent_without = await served(scopes.unloaded, kept=False, hits=[shared_hit])
    assert texts(with_kept) == (["shared then"], ["shared then"], [k - 10])
    assert [a.model_dump() for a in with_kept] == [a.model_dump() for a in without]
    # The term binds the ids of the kept sets the scope holds, none in a namespace that
    # never held one; under ClickHouse's label-set store a capped shadow's term binds none.
    assert _less_kept_ids(sent_with) == _less_kept_ids(sent_without)
    assert all(params.get("uk_sets", []) == [] for _sql, params in sent_without)
    # A kept set the reader's copy of the sets lacks.
    lacked, _sent = await served(scopes.unloaded, kept=True, hits=[shared_hit])
    if shadow == _CAPPED and authority == "clickhouse":
        assert texts(lacked) == texts(with_kept)
    else:
        assert texts(lacked) == (None, None, [])
    # The holder reads the kept revision: beside the shared one under the ClickHouse
    # authority, which serves every ingestion live then, and alone under Postgres's.
    kept_hit = ChunkHit(
        _SHADOW,
        URI,
        0,
        "kept then",
        [],
        0.1,
        doc_version=k - 5,
        label_set_id=_KEPT_SET,
        reach_removed=(),
    )
    held, _sent = await served(scopes.holder, kept=True, hits=[kept_hit, shared_hit])
    if authority == "clickhouse":
        assert texts(held) == (["shared then", "kept then"], ["kept then"], [k - 10, k - 5])
    else:
        assert texts(held) == (["kept then"], ["kept then"], [k - 5])


@needs_clickhouse
@pytest.mark.parametrize("shadow", [_LOADED_WHOLE, _CAPPED])
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_newer_revision_the_reader_cannot_read_that_is_not_kept_still_hides_it(
    monkeypatch: pytest.MonkeyPatch, authority: str, shadow: str
) -> None:
    """The statements on the real tables, for the reader of `_kept_scopes`: the newer
    revision in the derived shadow is of a labelled set it does not read that holds no
    kept entry (`_UNHELD_SET`), a revision every reader of that set reads as the
    document's. Fails when the document read at the time asked, by revision, or the
    search's ingestions serve the older shared revision in its place, as they do for
    another person's kept revision."""
    asked = past_time._Asked.at(utc_now() - timedelta(days=1))
    tables = _kept_world(asked, kept=True, label_set_id=_UNHELD_SET, entries=("r2#0",))
    _scoped(monkeypatch, _kept_scopes(authority, shadow).reader)
    newest_only = authority == "postgres"
    assert await _read_then(tables, asked, newest_only=newest_only) == ([], [], [])


@needs_clickhouse
@pytest.mark.parametrize("mode", [Rows.NONE, Rows.OWN], ids=["none", "own"])
@pytest.mark.parametrize("shadow", [_LOADED_WHOLE, _CAPPED])
async def test_under_per_item_none_or_own_a_kept_set_that_carries_items_is_left_out_for_its_holder(
    monkeypatch: pytest.MonkeyPatch, shadow: str, mode: Rows
) -> None:
    """The statements on the real tables. The holder's kept set carries items it was
    checked for (`per_item`), so a read under `none`, or under `own`, which renders as
    `none` on `loom.chunks` (a table that names no writer), leaves the kept revision out
    as it leaves out every per-item row, and a read under `admitted` serves it. Fails when
    the kept revision, unread under that mode, hides the shared one from its own holder,
    or when the holder is not served it under `admitted`."""
    holder = replace(
        _kept_scopes("clickhouse", shadow).holder,
        shadows={_SHADOW: (_READ_SET, _KEPT_SET)},
        per_item={_SHADOW: frozenset({_KEPT_SET})},
    )
    asked = past_time._Asked.at(utc_now() - timedelta(days=1))
    tables = _kept_world(asked, kept=True, item_set_id=11)
    _scoped(monkeypatch, holder)
    with label_scope.per_item_ceiling(mode):
        assert await _read_then(tables, asked) == (["shared then"], ["shared then"], [asked.k - 10])
    assert await _read_then(tables, asked) == (
        ["shared then", "kept then"],
        ["kept then"],
        [asked.k - 10, asked.k - 5],
    )


@needs_clickhouse
async def test_past_the_ids_one_term_binds_the_kept_term_reads_the_sets_the_shadows_term_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statements on the real tables. A shadow loaded whole whose readable sets are
    more than one term binds (`SHADOW_IDS_BOUND_MAX`) is read through a subquery of
    `loom.label_sets` under ClickHouse's label-set store (`_shadow_term`), while the kept
    term binds the loaded kept sets the reader does not read. Fails when the two disagree:
    the reader served the kept revision or nothing, or the holder not served it."""
    many = tuple(range(10**18, 10**18 + label_scope.SHADOW_IDS_BOUND_MAX))
    reader = LabelScope(
        targets=(NS,),
        shadows={_SHADOW: (_READ_SET, *many)},
        org=ORG,
        admit=label_scope.AdmitContext(allowed=frozenset({"r1#0"}), reader="r"),
        loaded={_SHADOW: frozenset({_READ_SET, _KEPT_SET, *many})},
        kept={_SHADOW: frozenset({_KEPT_SET})},
    )
    holder = replace(
        reader,
        shadows={_SHADOW: (_READ_SET, _KEPT_SET, *many)},
        admit=label_scope.AdmitContext(allowed=frozenset({"r1#0"}), reader="p"),
    )
    asked = past_time._Asked.at(utc_now() - timedelta(days=1))
    tables = _kept_world(asked, kept=True)
    _scoped(monkeypatch, reader)
    assert await _read_then(tables, asked) == (["shared then"], ["shared then"], [asked.k - 10])
    assert all(
        "FROM loom.label_sets" in sql and params["uk_sets"] == [_KEPT_SET]
        for sql, params in tables.sent
    )
    _scoped(monkeypatch, holder)
    assert await _read_then(tables, asked) == (
        ["shared then", "kept then"],
        ["kept then"],
        [asked.k - 10, asked.k - 5],
    )


@needs_clickhouse
async def test_the_kept_sets_a_reader_does_not_read_are_bound_in_parameters_that_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statements on the real tables. A shadow can hold as many kept sets as the
    loader reads, and 6,000 ids take more than one form field. Fails when a parameter is
    longer than one field carries, when the reader is not served the shared revision, when
    a reader of a set of the shadow sends a statement whose text depends on whether the
    shadow keeps a set, or when a request that reads every kept set sends other statements
    or parameters than a shadow without kept sets takes, or one that reads no set of the
    shadow adds a term."""
    asked = past_time._Asked.at(utc_now() - timedelta(days=1))
    tables = _kept_world(asked, kept=True)
    many = frozenset({_KEPT_SET, *range(10**18, 10**18 + 6_000)})
    reader = replace(_KEPT_READER, kept={_SHADOW: many})

    async def reads(scope: LabelScope) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
        _scoped(monkeypatch, scope)
        tables.answers.clear()
        return await _read_then(tables, asked), tables.sent

    served, sent = await reads(reader)
    assert served == (["shared then"], ["shared then"], [asked.k - 10])
    assert all("uk_sets_1" in params for _sql, params in sent)
    _served, one = await reads(_KEPT_READER)
    _served, none = await reads(replace(_KEPT_READER, kept={}))
    assert [sql for sql, _params in one] == [sql for sql, _params in none]
    assert all("uk_sets" in params for _sql, params in none)
    # Reading every kept set binds an empty list, as a shadow without kept sets does;
    # reading no set of the shadow adds no term.
    assert (await reads(_KEPT_HOLDER))[1] == (await reads(replace(_KEPT_HOLDER, kept={})))[1]
    unread = (await reads(replace(reader, shadows={})))[1]
    assert not any("uk_shadow" in params for _sql, params in unread)


# A line of `EXPLAIN actions = 1` that filters a statement's rows, a `PREWHERE` one too, by
# the kept-set term over an empty list.
_KEPT_TERM_FILTER = re.compile(
    r"\b(?:Prewhere filter|Filter) column: .*\bhas\(\[\], label_set_id\)"
)
# The settings under which `EXPLAIN` shows the plan of a subquery an `IN` reads.
_SUBQUERY_PLANS = {"use_index_for_in_with_subqueries": 0, "optimize_move_to_prewhere": 0}


@needs_clickhouse
async def test_with_no_kept_set_to_leave_out_each_read_still_filters_by_the_kept_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plans on the real tables (`EXPLAIN actions = 1`). For a reader of a set of the
    shadow and no kept set it does not read, the document read at a time, by revision and
    the ingestions then (`passages_at`, `passages_of_revision`, `ingestions_at`) each
    still filter their rows by `has` over the empty list, so each reads `label_set_id` as
    it does with a kept set to leave out, and the bytes it reads do not tell the reader
    whether the shadow keeps one. The term of `passages_of_revision` sits in its inner
    pick, a subquery whose plan `EXPLAIN` shows where the set it builds reads no index
    (`use_index_for_in_with_subqueries`) and no filter moves to `PREWHERE`; neither setting
    changes which terms a plan folds. Fails when the list is bound inline: ClickHouse
    folds `IN` over an empty list parameter out of the plan, so that inner pick reads no
    `label_set_id`."""
    asked = past_time._Asked.at(utc_now() - timedelta(days=1))
    tables = _kept_world(asked, kept=False)
    _scoped(monkeypatch, replace(_KEPT_READER, kept={}))
    await _read_then(tables, asked)
    termed = [(sql, params) for sql, params in tables.sent if "uk_shadow" in params]
    assert len(termed) == 3 and all(params["uk_sets"] == [] for _sql, params in termed)
    for sql, params in termed:
        rows = run(tables.setup, f"EXPLAIN actions = 1 {sql}", params, settings=_SUBQUERY_PLANS)
        plan = [r["explain"] for r in rows]
        assert any(_KEPT_TERM_FILTER.search(line) for line in plan), (sql, plan)


# ------------------------------------------- a search and what ranked its lexical leg


async def test_a_search_at_a_past_time_names_what_ranked_its_lexical_leg(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lexical leg runs as it is over stand-in statements, in a namespace whose
    postings are complete. Its ranking returns a full window of chunks of one score for
    a page of two, so the group statement fills the page. Fails when the answer for a
    past record time leaves out what ranked the leg, which is the chunks' text, or the
    leg whose tie group the short list ordered."""
    legs = past_time._ranked_at  # `_Search` stands in for it
    world = _Search(monkeypatch, now)
    monkeypatch.setattr(past_time, "_ranked_at", legs)
    tied = [
        {
            "namespace": NS,
            "source_uri": f"notes/{at}.md",
            "chunk_idx": 0,
            "doc_version": world.k - 5,
            "content": "tide tables",
            "context": "",
            "tags": [],
            "distance": at / 10,
            "lexical": 2.0,
            "lexical_bits": 2000,
        }
        for at in range(4)
    ]

    async def stats(_ch: Any, **asked: Any) -> tuple[float, list[float]]:
        return 10.0, [1.0] * len(asked["tokens"])

    bm25 = lexical_leg.knowledge_bm25
    monkeypatch.setattr(bm25, "lexical_stats", stats)
    monkeypatch.setattr(bm25, "postings_namespaces", AsyncMock(return_value=frozenset({NS})))
    monkeypatch.setattr(lexical_leg.lexical, "ranked", AsyncMock(return_value=tied))
    monkeypatch.setattr(lexical_leg.lexical, "tie_group", AsyncMock(return_value=tied[:2]))
    monkeypatch.setattr(
        lexical_leg.source_candidates, "chunks_at", AsyncMock(return_value=tied[:2])
    )
    # The rows' distances, which their copy rows hold.
    distances = {
        (r["namespace"], r["source_uri"], r["chunk_idx"], r["doc_version"]): r["distance"]
        for r in tied
    }
    monkeypatch.setattr(lexical_leg.copy_repo, "distances", AsyncMock(return_value=distances))
    out = await world.run(search_mode="lexical", top_k=2, collapse_sections=False)
    assert (out.lexical_methods, out.tie_shortlisted_legs) == (["text"], ["lexical"])


# ------------------------------------------------------- a search at a past time and a reranker


@pytest.mark.parametrize("state", ["applied", "skipped"])
async def test_a_search_at_a_past_time_serves_the_rerankers_order_or_the_fused_one(
    now: datetime, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """The legs rank three chunks of today's model live at the time asked, and the
    request names a reranker that reverses them or skips the call. Fails when the search
    fails, when an applied rerank does not order the page and name its endpoint in
    `reranked_by`, or when a skipped one moves a hit or names it."""
    from server.knowledge.app import hit_documents
    from server.memory.app import rerank as rerank_mod

    world = _Search(monkeypatch, now)
    uris = ["notes/a.md", "notes/b.md", "notes/c.md"]
    world.unread = [(uri, world.k - 5) for uri in uris]
    world.read_by_legs = set(uris)
    fused = [
        ChunkHit(NS, uri, 0, f"text of {uri}", [], 0.1, doc_version=world.k - 5, score=3.0 - i)
        for i, uri in enumerate(uris)
    ]
    monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=fused))
    monkeypatch.setattr(hit_documents, "fill", AsyncMock())
    monkeypatch.setattr(live, "_rerank_endpoint", lambda _input: "acme")

    async def outcome(**asked: Any) -> rerank_mod.RerankOutcome:
        if state == "skipped":
            return rerank_mod.RerankOutcome(asked["candidates"], "skipped", "timeout")
        return rerank_mod.RerankOutcome(list(reversed(asked["candidates"])), "applied")

    monkeypatch.setattr(rerank_mod, "rerank_outcome", outcome)
    out = await world.run(collapse_sections=False)
    served = [hit.source_uri for hit in out.results]
    if state == "applied":
        assert (served, out.reranked_by) == (uris[::-1], "acme")
    else:
        assert (served, out.reranked_by) == (uris, "")
