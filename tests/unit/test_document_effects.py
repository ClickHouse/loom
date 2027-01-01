"""`document_effects`: a route's documents are planned a few at a time over one read of
their parse records and inserted in waves, one insert per table a wave; a failure defers
anchoring and never fails the write, while a nested claim is raised; and a write's answer
names only the open marks its caller is served, while its plan reads them all."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest

from server.auth import context, fail_closed, namespace_labels
from server.core import ch as ch_client
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_anchors import MarkRef
from server.knowledge.app import (
    anchoring,
    code_readers,
    document_effects,
    link_targets,
    mark_writes,
)
from server.knowledge.app.anchoring import AnchorOutcome, RevisionPlan
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.mark_writes import MarkWrites
from server.knowledge.app.source_claims import ClaimNested
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_grammar import AnchorWarning
from server.knowledge.domain.anchor_rows import anchor_row
from server.knowledge.domain.marks import Mark
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_marks import DocIdentity, DocRow, EpisodeLabel
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentRow
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as, principal
from tests.unit.test_anchoring import BILLING, GUIDE, _by_declared, _plan, _reads, install_world
from tests.unit.test_anchoring import _doc as _text_doc
from tests.unit.test_document_marks_reads_sql import MARK, _open_mark

pytestmark = pytest.mark.document_anchors

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
RECORDS = "FROM loom.document_parses FINAL"
OPEN_MARKS = "FROM loom.document_open_marks FINAL"


def _ctx(i: int, *, deleted: bool = False) -> WriteContext:
    row = DocumentRow(
        org="acme",
        namespace="docs",
        source_uri=f"doc://d{i}.md",
        doc_id=f"d{i}",
        content=f"# D{i}\n",
        version=1,
        ingested_at=T0,
    )
    if deleted:
        return WriteContext.deleted(row, route="knowledge.bulk_delete", actor="ada")
    return WriteContext("acme", "docs", row.source_uri, "knowledge.bulk_add", "ada", None, row)


def _plan_of(uri: str, *, parse: bool = True) -> RevisionPlan:
    """A plan that parses `uri` (one anchor row and its record), or that finds its record
    current (nothing to insert)."""
    anchor = anchor_row({"source_uri": uri, "anchor_key": "a1"}, version=1)
    record = cast(ParseRow, {"source_uri": uri})
    warning = AnchorWarning("no_repository_scope", declared=uri)
    return RevisionPlan(
        "docs",
        uri,
        anchors=[anchor] if parse else [],
        parse=record if parse else None,
        outcome=AnchorOutcome([warning]),
    )


class _Planner:
    """`plan_revision` and `delete_plan`: a plan per document, and how many ran at once."""

    def __init__(
        self, fail: dict[str, BaseException] | None = None, current: frozenset[str] = frozenset()
    ) -> None:
        self.fail = fail or {}
        self.current = current  # the documents whose record already describes them
        self.running = 0
        self.most = 0
        self.deleters: list[str] = []  # the writer each delete_plan was given

    async def plan(self, uri: str) -> RevisionPlan:
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0)
        self.running -= 1
        if uri in self.fail:
            raise self.fail[uri]
        return _plan_of(uri, parse=uri not in self.current)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _Planner:
        async def revision(row: DocumentRow, **_: Any) -> RevisionPlan:
            return await self.plan(row.source_uri)

        async def deleted(org: str, ns: str, uri: str, *, writer: str, **_: Any) -> RevisionPlan:
            self.deleters.append(writer)
            return await self.plan(uri)

        monkeypatch.setattr(anchoring, "plan_revision", revision)
        monkeypatch.setattr(anchoring, "delete_plan", deleted)
        return self


def _ch(monkeypatch: pytest.MonkeyPatch, records: Sequence[dict[str, Any]] = ()) -> RecordingCH:
    """A store whose parse record reads answer `records`, and which holds no open mark."""
    return RecordingCH().on(RECORDS, list(records)).on(OPEN_MARKS, []).install(monkeypatch)


def _inserts(ch: RecordingCH) -> list[tuple[str, int]]:
    return [(s.table or "", len(s.rows)) for s in ch.calls if s.kind == "insert"]


async def test_bulk_add_of_500_inserts_once_per_table_per_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch(monkeypatch)
    planner = _Planner().install(monkeypatch)
    ctxs = [_ctx(i) for i in range(500)]
    outcomes = await document_effects.after_publish_many(ctxs)
    wave = [("loom.document_anchors", 100), ("loom.document_parses", 100)]
    assert _inserts(ch) == wave * 5  # anchors before each wave's parse records
    assert planner.most == document_effects.EFFECTS_CONCURRENCY
    assert [o.warnings[0].declared for o in outcomes] == [c.source_uri for c in ctxs]


async def test_a_metadata_write_inserts_no_parse_row(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _ch(monkeypatch)

    async def unchanged(row: DocumentRow, **_: Any) -> RevisionPlan:
        return RevisionPlan("docs", row.source_uri, anchors=[], parse=None, outcome=AnchorOutcome())

    monkeypatch.setattr(anchoring, "plan_revision", unchanged)
    assert await document_effects.after_publish(_ctx(1)) == AnchorOutcome()
    assert _inserts(ch) == []


def _unlinked(ch: RecordingCH) -> RecordingCH:
    """A delete reads its document's edges to end its replaces links."""
    return ch.on("FROM loom.document_links", [])


async def test_deletes_run_in_the_same_waves(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _unlinked(_ch(monkeypatch))
    planner = _Planner().install(monkeypatch)
    ctxs = [_ctx(i, deleted=True) for i in range(150)]
    await document_effects.after_delete_many(ctxs)
    assert set(planner.deleters) == {"ada"}  # the deleter writes the tombstones
    assert _inserts(ch) == [
        ("loom.document_anchors", 100),
        ("loom.document_parses", 100),
        ("loom.document_anchors", 50),
        ("loom.document_parses", 50),
    ]


async def test_a_failed_plan_defers_only_its_document_and_each_is_counted_by_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _unlinked(_ch(monkeypatch))
    failed = {"doc://d1.md": RuntimeError("index read failed")}
    _Planner(failed, current=frozenset({"doc://d3.md"})).install(monkeypatch)
    counted: list[tuple[str, int]] = []
    waits: list[float] = []

    def record(*, outcome: str, ms: float, rows_written: int) -> None:
        counted.append((outcome, rows_written))
        waits.append(ms)

    monkeypatch.setattr(document_effects, "record_document_anchoring", record)
    ctxs = [_ctx(0), _ctx(1), _ctx(2, deleted=True), _ctx(3)]
    outcomes = await document_effects.after_publish_many(ctxs)
    assert [len(o.warnings) for o in outcomes] == [1, 0, 1, 1]
    assert [o.deferred for o in outcomes] == [False, True, False, False]
    assert _inserts(ch) == [("loom.document_anchors", 2), ("loom.document_parses", 2)]
    assert counted == [("parsed", 2), ("deferred", 0), ("deleted", 2), ("restamped", 0)]
    # every document of a wave waited for the wave's plans and inserts
    assert len(set(waits)) == 1 and waits[0] > 0


async def test_a_failed_insert_defers_the_wave_and_the_write_stands(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Every document of the wave answers no warning, and one log line names the cause."""
    _ch(monkeypatch)
    _Planner().install(monkeypatch)

    async def refused(plans: Sequence[RevisionPlan], **_: Any) -> None:
        raise ConnectionError("ClickHouse went away")

    monkeypatch.setattr(anchoring, "write_plans", refused)
    with caplog.at_level(logging.WARNING, logger=document_effects.log.name):
        outcomes = await document_effects.after_publish_many([_ctx(i) for i in range(5)])
    assert outcomes == [AnchorOutcome(deferred=True)] * 5
    named = ", ".join(f"acme/docs/doc://d{i}.md" for i in range(3))
    assert [r.getMessage() for r in caplog.records] == [
        f"anchoring deferred for 5 documents ({named}): ConnectionError"
    ]


async def test_a_wave_reads_its_parse_records_once_and_hands_each_plan_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan reads its own record or open marks (a statement per document),
    or a wave's read hands a document another one's record."""
    record = {
        "source_uri": "doc://d1.md",
        "doc_version": 1,
        "tombstoned_at": None,
        "sections": [],
        "fm_links": [],
        "md_links": [],
    }
    ch = _ch(monkeypatch, [dict(record)])
    seen: dict[str, ParseRow | None] = {}

    async def revision(row: DocumentRow, *, wave: anchoring.WaveReads, **_: Any) -> RevisionPlan:
        seen[row.source_uri] = wave.record(row.org, row.namespace, row.source_uri)
        return _plan_of(row.source_uri)

    async def deleted(org: str, ns: str, uri: str, *, wave: anchoring.WaveReads, **_: Any) -> Any:
        seen[uri] = wave.record(org, ns, uri)
        return _plan_of(uri)

    monkeypatch.setattr(anchoring, "plan_revision", revision)
    monkeypatch.setattr(anchoring, "delete_plan", deleted)
    ctxs = [_ctx(i, deleted=i == 2) for i in range(150)]
    await document_effects.after_publish_many(ctxs)
    reads = [c for c in ch.calls if c.kind != "insert" and RECORDS in c.sql]
    assert [len(c.params["uris"]) for c in reads] == [100, 50]  # one read a wave
    mark_reads = [c for c in ch.calls if c.kind != "insert" and OPEN_MARKS in c.sql]
    assert [len(c.params["docs"]) for c in mark_reads] == [100, 50]
    assert seen.pop("doc://d1.md") == record
    assert set(seen) == {c.source_uri for c in ctxs} - {"doc://d1.md"}
    assert set(seen.values()) == {None}


async def test_a_failed_record_read_defers_the_wave(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)  # the record read is unrouted: it fails
    planner = _Planner().install(monkeypatch)
    outcomes = await document_effects.after_publish_many([_ctx(i) for i in range(3)])
    assert outcomes == [AnchorOutcome(deferred=True)] * 3
    assert planner.most == 0 and _inserts(ch) == []


async def test_a_wave_asks_once_whether_the_writer_reads_a_code_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ch(monkeypatch)
    asked: list[str] = []

    async def reach(org: str, namespace: str, role: object) -> bool:
        asked.append(namespace)
        return True

    async def revision(row: DocumentRow, *, writer_reads: Any, **_: Any) -> RevisionPlan:
        assert await writer_reads("acme-billing")
        return _plan_of(row.source_uri)

    monkeypatch.setattr(code_readers, "row_reach", reach)
    monkeypatch.setattr(anchoring, "plan_revision", revision)
    settings_type = type(code_readers.settings)
    monkeypatch.setattr(settings_type, "auth_actually_required", lambda self: False)
    await document_effects.after_publish_many([_ctx(i) for i in range(3)])
    assert asked == ["acme-billing"]


@pytest.mark.parametrize("where", ["plan", "insert"])
async def test_a_nested_claim_is_raised_never_deferred(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    _ch(monkeypatch)
    _Planner({"doc://d0.md": ClaimNested("nested")} if where == "plan" else {}).install(monkeypatch)
    if where == "insert":

        async def nested(plans: Sequence[RevisionPlan], **_: Any) -> None:
            raise ClaimNested("nested")

        monkeypatch.setattr(anchoring, "write_plans", nested)
    with pytest.raises(ClaimNested):
        await document_effects.after_publish_many([_ctx(0), _ctx(1)])


async def test_a_write_with_no_principal_on_an_authenticated_deployment_reads_as_a_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ch(monkeypatch)
    seen: list[object] = []

    async def revision(row: DocumentRow, *, writer_reads: object, **_: Any) -> RevisionPlan:
        seen.append(writer_reads)
        return _plan_of(row.source_uri)

    monkeypatch.setattr(anchoring, "plan_revision", revision)
    settings_type = type(code_readers.settings)
    monkeypatch.setattr(settings_type, "auth_actually_required", lambda self: True)
    await document_effects.after_publish(_ctx(0))
    monkeypatch.setattr(settings_type, "auth_actually_required", lambda self: False)
    await document_effects.after_publish(_ctx(1))
    assert seen[0] is None
    assert callable(seen[1])


# Document B' of set 9 stood at the shadow address with marks 1 and 2 open; a writer who
# reads both sets rewrote it as B of set 7, whose wave carried those marks through B's
# parse, each episode withheld with set 9, and B's own text opened marks 3 and 4. A write
# plans to close the marks of its sections s1 and s3.
SHADOW = naming.shadow_of("docs")
LEFT = {1: "s1", 2: "s2"}
OWN = {3: "s3", 4: "s4"}
CLOSES = frozenset({"s1", "s3"})
EVERY = [MARK.format(n) for n in (*LEFT, *OWN)]


def _shadow_ctx(*, deleted: bool) -> WriteContext:
    row = DocumentRow(
        org="acme",
        namespace=SHADOW,
        source_uri="doc://a.md",
        doc_id="a",
        content="# A\n",
        version=3,
        ingested_at=T0,
    )
    if deleted:
        return WriteContext.deleted(row, route="knowledge.delete", actor="ada")
    return WriteContext("acme", SHADOW, row.source_uri, "knowledge.upsert", "ada", row, row)


async def _held_at_the_shadow(*, left: bool = True) -> None:
    for n, section in [*(LEFT.items() if left else ()), *OWN.items()]:
        label = EpisodeLabel((9, ()) if n in LEFT else (7, ()), withheld=n in LEFT)
        mark = replace(_open_mark(section, T0), mark_id=MARK.format(n))
        row = DocRow("acme", DocIdentity("-", "-", "-"), "human:ada", {}, 1, label)
        await document_marks.insert(document_marks.EPISODES, [document_marks.mark_row(mark, row)])
        await document_marks.insert(document_marks.OPEN, [document_marks.open_row(mark, row)])


def _refs(held: Sequence[Mark]) -> list[MarkRef]:
    return [MarkRef(mark_id=m.mark_id, section=m.section_key, cause=m.cause) for m in held]


def _noted(rows: int) -> None:
    """One statement on the bound work as the client notes its summary
    (`ch_request_cost.note_result_summary`): `rows` read, 100 bytes a row."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )


class _KeptReads(KeptCH):
    """`KeptCH` that keeps the text of each read it runs, and notes each statement
    (`_noted`)."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.reads: list[str] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[Any]:
        self.reads.append(sql)
        rows = await super().query_all(sql, params, **kw)
        _noted(len(rows))
        return rows

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        await super().insert(table, rows, *a, **kw)
        _noted(0)


class _NotedCH(RecordingCH):
    """`RecordingCH` that notes each statement (`_noted`)."""

    def _read(self, kind: str, sql: str, params: dict[str, Any] | None, *a: Any) -> Any:
        rows = super()._read(kind, sql, params, *a)
        _noted(len(rows))
        return rows

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        await super().insert(table, rows, *a, **kw)
        _noted(0)


class _Shadow(NamedTuple):
    ch: RecordingCH  # every other statement
    kept: _KeptReads  # the mark tables
    planned: list[list[str]]  # the ids of the open marks each plan read


# B's head at the shadow address, as a wave's label read finds it (`mark_label_heads`).
HEAD_B: dict[str, Any] = {
    "version": 3,
    "superseded_at": None,
    "label_set_id": 7,
    "reach_removed": [],
}


async def _at_the_shadow(
    monkeypatch: pytest.MonkeyPatch, path: Path, *, left: bool = True
) -> _Shadow:
    """The shadow address's marks on clickhouse-local (B''s marks 1 and 2 only when
    `left`), its head B's, its scope set 7's, each statement noted on the bound work, and
    plans that settle the marks they read: a revision closes those of sections s1 and s3,
    a delete every one."""
    ch, kept = _shadow_store(monkeypatch, path)
    await _held_at_the_shadow(left=left)
    kept.reads.clear()
    planned: list[list[str]] = []

    def settled(held: Sequence[Mark], *, every: bool) -> AnchorOutcome:
        planned.append(sorted(m.mark_id for m in held))
        closed = [m for m in held if every or m.section_key in CLOSES]
        return AnchorOutcome(
            marks_cleared=_refs(closed), marks_open=_refs([m for m in held if m not in closed])
        )

    async def revision(row: DocumentRow, *, wave: anchoring.WaveReads, **_: Any) -> Any:
        held = wave.open_marks(row.org, row.namespace, row.source_uri)
        outcome = settled(held, every=False)
        return RevisionPlan(row.namespace, row.source_uri, anchors=[], parse=None, outcome=outcome)

    async def deleted(org: str, ns: str, uri: str, *, wave: anchoring.WaveReads, **_: Any) -> Any:
        outcome = settled(wave.open_marks(org, ns, uri), every=True)
        return RevisionPlan(ns, uri, anchors=[], parse=None, outcome=outcome)

    monkeypatch.setattr(anchoring, "plan_revision", revision)
    monkeypatch.setattr(anchoring, "delete_plan", deleted)
    return _Shadow(ch, kept, planned)


def _shadow_store(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *,
    strict: bool = True,
    head: Mapping[str, Any] = HEAD_B,
) -> tuple[RecordingCH, _KeptReads]:
    """The shadow address's mark tables on clickhouse-local, its head B's (`head`), its
    scope set 7's, and every other statement on a fake, which answers a read it has no
    route for with no row unless `strict`; each statement noted on the bound work."""
    ch = _unlinked(_NotedCH(strict=strict).on(RECORDS, []).on(OPEN_MARKS, []).install(monkeypatch))
    tables = ("document_open_marks", "document_marks", "document_mark_events")
    kept = _KeptReads(path, *(ddl(t) for t in tables))
    monkeypatch.setattr(document_marks, "_default_client", lambda: kept)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (7,)})

    async def newest_rows(org: str, ns: str, uris: list[str], *_: Any) -> dict[str, Any]:
        found = {u: {"source_uri": u, **head} for u in uris if ns == SHADOW}
        _noted(len(found))
        return found

    async def body_marks_of(org: str, repo_ids: Any) -> dict[str, Any]:
        _noted(len(repo_ids))  # the repositories' options (`code.index_states`)
        return {}

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(documents_repo, "_newest_rows", newest_rows)
    monkeypatch.setattr(mark_writes, "body_marks_of", body_marks_of)
    return ch, kept


def _set_7_writer() -> AbstractContextManager[Any]:
    return acting_as(principal("writer", namespaces=("docs",)))


def _open_reads(kept: _KeptReads) -> list[str]:
    return [sql for sql in kept.reads if document_marks.OPEN in sql]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    "seam", ["after_publish", "after_publish_many", "after_delete", "after_delete_many"]
)
async def test_a_write_at_a_shadow_address_answers_no_open_mark_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seam: str
) -> None:
    """A caller of set 7 alone writes B again: an upsert's or an add's effects
    (`after_publish`), a batch entry's (`after_publish_many`), a delete's (`after_delete`)
    or a bulk delete's (`after_delete_many`). The plan reads every open mark at the
    address, B''s too, over the real read on clickhouse-local, and settles them; the
    answer names only the caller's own: mark 3 cleared and mark 4 open, or both cleared by
    a delete. Fails when the answer lists marks 1 or 2, whose ids and sections, and the
    parts each carries, the caller's reads never served."""
    shadow = await _at_the_shadow(monkeypatch, tmp_path)
    ctx = _shadow_ctx(deleted=seam.startswith("after_delete"))
    effects = getattr(document_effects, seam)
    with _set_7_writer():
        out = (await effects([ctx]))[0] if seam.endswith("_many") else await effects(ctx)
    assert shadow.planned == [EVERY]  # the plan reads them all
    cleared = sorted(r.mark_id for r in out.marks_cleared)
    still = sorted(r.mark_id for r in out.marks_open)
    if ctx.row is None:
        assert (cleared, still) == ([MARK.format(3), MARK.format(4)], [])
    else:
        assert (cleared, still) == ([MARK.format(3)], [MARK.format(4)])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_writes_statements_are_the_same_whatever_marks_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The caller of set 7 writes B over an address that holds B's marks 3 and 4 alone, and
    again over one that also holds B''s marks 1 and 2, which it is not served: both waves
    answer marks 3 and 4 alone and run the same statements, as many of each, with the same
    text. Fails when what a write reads, or how often, depends on marks its caller
    cannot read."""
    runs: list[tuple[list[str], list[tuple[str, str | None, str]]]] = []
    for left in (False, True):
        shadow = await _at_the_shadow(monkeypatch, tmp_path / f"left-{left}", left=left)
        with _set_7_writer():
            out = await document_effects.after_publish(_shadow_ctx(deleted=False))
        answered = sorted(r.mark_id for r in [*out.marks_cleared, *out.marks_open])
        assert answered == [MARK.format(3), MARK.format(4)]
        assert len(_open_reads(shadow.kept)) == 1
        runs.append((shadow.kept.reads, [(c.kind, c.table, c.sql) for c in shadow.ch.calls]))
    assert runs[0] == runs[1]


CLOSE = marks.Close(how="text_changed", by="human:ada", by_kind="person", channel="", at=T0)


async def _closes_mark_1(row: DocumentRow, *, wave: anchoring.WaveReads, **_: Any) -> Any:
    """A revision whose text no longer holds section s1: it closes mark 1, B''s, when the
    address holds it, and nothing else."""
    held = wave.open_marks(row.org, row.namespace, row.source_uri)
    gone = [m for m in held if m.mark_id == MARK.format(1)]
    writes = MarkWrites()
    for m in gone:
        closed = marks.close_parts(m, {"k1"}, CLOSE)
        assert closed is not None
        writes.add(row.org, DocIdentity("-", "-", "-"), before=m, after=closed, actor="human:ada")
    outcome = AnchorOutcome(
        marks_cleared=_refs(gone), marks_open=_refs([m for m in held if m not in gone])
    )
    return RevisionPlan(
        row.namespace, row.source_uri, anchors=[], parse=None, outcome=outcome, marks=writes
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_writes_counted_work_is_the_same_whatever_marks_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The caller of set 7 writes B in an HTTP request, over an address that holds B's
    marks 3 and 4 alone, and again over one that also holds B''s marks 1 and 2, which it
    is not served, and its plan closes mark 1. The wave reads the marks with their
    episodes and writes mark 1's close with its labels read (the head, the text stamps,
    the episode labels, the repositories' options) and its inserts, and the request counts
    the same work either way: the same statements, rows and bytes, and the same `ch` part
    of `Server-Timing`. Fails when the bytes of the open marks read, or the statements of
    a close the caller cannot see, count on the request."""
    runs: list[tuple[Any, ...]] = []
    for left in (False, True):
        await _at_the_shadow(monkeypatch, tmp_path / f"left-{left}", left=left)
        monkeypatch.setattr(anchoring, "plan_revision", _closes_mark_1)
        bag = request_work.RequestWork()
        with (
            request_work.http_owner({}),
            request_work.bind(bag),
            ch_client.query_tag("knowledge.upsert req-1"),
            _set_7_writer(),
        ):
            out = await document_effects.after_publish(_shadow_ctx(deleted=False))
            timing = server_timing_header(5, narrowed=False)
        answered = sorted(r.mark_id for r in [*out.marks_cleared, *out.marks_open])
        assert answered == [MARK.format(3), MARK.format(4)]
        still = await document_marks.open_of_documents("acme", [(SHADOW, "doc://a.md")])
        assert sorted(m.mark_id for m in still[(SHADOW, "doc://a.md")]) == (
            [MARK.format(2), *answered] if left else answered
        )
        work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements)
        runs.append((work, [p for p in timing.split(", ") if p.startswith("ch;")]))
    assert runs[0] == runs[1]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_shadow_wave_leaves_no_fact_in_its_requests_memos_and_marks_what_it_could_not_verify(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The caller of set 7 writes B in an HTTP request at the shadow address, whose wave
    learns a fact into a memo of the request and into one bound to its principal, as a
    check of a decision named by an edge a hidden document left would, and meets a check
    it could not verify. After the wave neither memo holds the fact, so no later read of
    the request skips a statement for what the rows the caller may not read decided, and
    the request is marked as answered unverified. The writer is bound as a request binds
    it (`context.set_current_auth`), so the memos bound to the principal are the
    request's. Fails when the wave fills the request's memos or its principal's, or its
    private work hides the unverified check from the request."""
    await _at_the_shadow(monkeypatch, tmp_path)
    monkeypatch.setattr(anchoring, "plan_revision", _closes_mark_1)
    write_plans = anchoring.write_plans

    async def learning(*args: Any, **kwargs: Any) -> Any:
        request_work.memo("probe")["fact"] = True
        namespace_labels.principal_memo("probe")["fact"] = True
        fail_closed.note_answered_unverified()
        return await write_plans(*args, **kwargs)

    monkeypatch.setattr(anchoring, "write_plans", learning)
    bag = request_work.RequestWork()

    async def write() -> tuple[Any, ...]:
        # in this task's copy of the context, with the memos a request binds its caller
        context.set_current_auth(principal("writer", namespaces=("docs",)))
        out = await document_effects.after_publish(_shadow_ctx(deleted=False))
        return out, request_work.memo("probe"), namespace_labels.principal_memo("probe")

    with (
        request_work.http_owner({}),
        request_work.bind(bag),
        ch_client.query_tag("knowledge.upsert req-1"),
    ):
        out, *learned = await asyncio.create_task(write())
    assert not out.deferred
    assert (learned, bag.answered_unverified) == ([{}, {}], True)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("wave", ["move", "end_left_behind"])
async def test_a_wave_that_answers_no_one_plans_over_every_open_mark_and_reads_no_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wave: str
) -> None:
    """A wave whose outcome no caller reads takes the address's open marks without their
    episodes (`document_marks.open_of_documents`) and plans over all four, though a writer
    of set 7 makes it: the delete of B a move runs where B was, whose context answers no
    one (`WriteContext.answers`, as a move's and a restore's do); and the wave
    `end_left_behind` runs before that writer's row is stored over B deleted, which closes
    every mark B left, B''s too, though the writer is served none of them. Fails when such
    a wave reads the episodes beside its open marks, or plans over fewer marks."""
    shadow = await _at_the_shadow(monkeypatch, tmp_path)
    ctx = _shadow_ctx(deleted=True)
    if wave == "move":
        assert ctx.prior is not None
        moved = WriteContext.deleted(ctx.prior, route="knowledge.move", actor="ada", answers=False)
        with _set_7_writer():
            out = await document_effects.after_delete(moved)
    else:
        written: list[RevisionPlan] = []

        async def write_plans(plans: Sequence[RevisionPlan], **_: Any) -> None:
            written.extend(plans)

        monkeypatch.setattr(anchoring, "write_plans", write_plans)
        assert ctx.prior is not None
        with _set_7_writer():
            await document_effects.end_left_behind([ctx.prior], actor="ada")
        (plan,) = written
        out = plan.outcome
    assert shadow.planned == [EVERY]
    assert sorted(r.mark_id for r in out.marks_cleared) == EVERY
    (read,) = _open_reads(shadow.kept)
    assert " AS served" not in read and document_marks.EPISODES not in read


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_open_marks_a_write_that_changed_no_text_answers_are_those_its_caller_is_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`anchoring.marks_open`, what a write that changed no text answers (a stored draft's
    reply), read at the shadow address in an HTTP request for a caller of set 7, over B's
    marks alone and again with B''s beside them: marks 3 and 4, never B''s, and the same
    counted work. A draft is stored in its target today, so this pins the read itself.
    Fails when it answers every open mark at the address, or when the bytes of B''s count
    on the request."""
    runs: list[tuple[Any, ...]] = []
    for left in (False, True):
        await _at_the_shadow(monkeypatch, tmp_path / f"left-{left}", left=left)
        bag = request_work.RequestWork()
        with request_work.http_owner({}), request_work.bind(bag), _set_7_writer():
            refs = await anchoring.marks_open("acme", SHADOW, "doc://a.md")
        assert sorted(r.mark_id for r in refs) == [MARK.format(3), MARK.format(4)]
        runs.append((bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes))
    assert runs[0] == runs[1]


# B of set 7 at the shadow address: its text before anchored `charge` in its Billing
# section (anchor J); the index then lost `charge`, and B's new text edits that section
# and still cites it, as the writer of set 7 stores it.
B_URI = "doc://guide.md"
B_EDITED = GUIDE.replace("Call `charge`", "Charge with `charge`")


def _b(text: str, version: int) -> DocumentRow:
    row = _text_doc(text, namespace=SHADOW, version=version)
    return row.model_copy(update={"label_set_id": 7})


def _mark_1(section_key: str, key: str) -> Mark:
    """B''s code mark 1 in `section_key`, one open part keyed `key`."""
    change = marks.PartChange(
        key=key,
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
        repo_id=BILLING.repo_id,
        code_namespace=BILLING.code_namespace,
    )
    out = marks.raise_parts(
        None,
        [change],
        namespace=SHADOW,
        source_uri=B_URI,
        cause="code",
        section_key=section_key,
        section_path=("Guide", "Billing"),
        section_sha256="h-before",
        at=T0,
        mark_id=MARK.format(1),
    )
    assert out is not None
    return out


async def _cited_after_its_loss(
    monkeypatch: pytest.MonkeyPatch, path: Path, mark_1: str | None
) -> WriteContext:
    """B's write of the edited text, over the real plan and the anchoring fakes of
    `test_anchoring`, each of their reads noted on the bound work. With `mark_1`, B''s
    mark 1 is open in J's section, carried through B's parse withheld with set 9,
    holding J's part (`holding`) or another one (`beside`)."""
    edited = _b(B_EDITED, 3)
    _shadow_store(
        monkeypatch, path, strict=False, head=HEAD_B | {"content_sha256": edited.content_sha256}
    )
    world = install_world(monkeypatch)
    monkeypatch.setattr(code_readers, "request_reads", lambda org: _reads(BILLING.code_namespace))
    before = _b(GUIDE, 2)
    first = await _plan(before)
    world.store(first)
    j = _by_declared(first)["src/billing.py#charge"]
    world.defs = [d for d in world.defs if d.name != "charge"]
    for name in ("records", "for_documents", "replaced"):
        _noting(monkeypatch, name)
    if mark_1 is not None:
        held = _mark_1(j["section_key"], j["anchor_key"] if mark_1 == "holding" else "k-other")
        label = EpisodeLabel((9, ()), withheld=True)
        row = DocRow("acme", DocIdentity("-", "-", "-"), "human:ada", {}, 1, label)
        await document_marks.insert(document_marks.EPISODES, [document_marks.mark_row(held, row)])
        await document_marks.insert(document_marks.OPEN, [document_marks.open_row(held, row)])
    return WriteContext("acme", SHADOW, B_URI, "knowledge.upsert", "ada", before, edited)


def _noting(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The world's fake of `name` (a parse record, anchor row or replaced read), noting
    each of its reads on the bound work."""
    owner = {
        "records": document_parses,
        "for_documents": document_anchors,
        "replaced": link_targets,
    }[name]
    read = getattr(owner, name)

    async def noted(*a: Any, **kw: Any) -> Any:
        found = await read(*a, **kw)
        _noted(len(found))
        return found

    monkeypatch.setattr(owner, name, noted)


async def _b_marks() -> list[tuple[str, str, list[str], EpisodeLabel | None]]:
    """B's open marks after the write: id, section, open part keys and episode label."""
    rows = await document_marks.open_rows_of_documents("acme", [(SHADOW, B_URI)])
    held = [document_marks.mark_of(r) for r in rows]
    keys = [("acme", m.namespace, m.source_uri, m.cause, m.mark_id) for m in held]
    labels = await document_marks.episode_labels(keys)
    return [
        (m.mark_id, m.section_key, [p["key"] for p in marks.open_parts(m)], labels.get(k))
        for m, k in zip(held, keys, strict=True)
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("mark_1", ["holding", "beside"])
async def test_a_part_the_heads_text_raises_goes_into_no_mark_its_readers_are_not_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mark_1: str
) -> None:
    """The writer of set 7 edits B's section that still cites `charge`, which the index
    lost, over the address alone and again with B''s mark 1 open there, withheld with set
    9, which holds J's part or another one. The write answers the same open mark either
    way, a new episode holding J's part under B's label, served, and leaves that mark
    alone open: mark 1 closes. Fails when J's part stays in mark 1 or goes into it, which
    no reader is served, and the answer, with no open mark, tells the caller a mark it
    cannot read stands there."""
    runs: list[tuple[Any, ...]] = []
    for left in (None, mark_1):
        ctx = await _cited_after_its_loss(monkeypatch, tmp_path / f"left-{left}", left)
        with _set_7_writer():
            out = await document_effects.after_publish(ctx)
        assert not out.deferred
        answered = (_refs_of(out.marks_open), _refs_of(out.marks_cleared))
        runs.append((answered, await _b_marks()))
    assert runs[0] == runs[1]
    answered, ((mark_id, _, parts, label),) = runs[0]
    assert answered == ([mark_id], []) and len(parts) == 1
    assert label == EpisodeLabel((7, ()), withheld=False)


def _refs_of(refs: Sequence[MarkRef]) -> list[str]:
    return sorted(r.mark_id for r in refs)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_writes_counted_work_over_its_real_plan_is_the_same_whatever_marks_it_is_not_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The writer of set 7 edits B's section that still cites `charge`, which the index
    lost, in an HTTP request, through the real plan: over the address alone, and again
    with B''s mark 1 open there, withheld with set 9 and holding J's part. The request
    counts the same work either way: the same statements, rows and bytes, and the same
    `ch` part of `Server-Timing`. Fails when the plan's reads count on the request: the
    read of whether a live document replaces B runs only when the plan opens a part, and
    a plan that takes J's part as open in mark 1 opens none."""
    runs: list[tuple[Any, ...]] = []
    for left in (None, "holding"):
        ctx = await _cited_after_its_loss(monkeypatch, tmp_path / f"left-{left}", left)
        bag = request_work.RequestWork()
        with (
            request_work.http_owner({}),
            request_work.bind(bag),
            ch_client.query_tag("knowledge.upsert req-1"),
            _set_7_writer(),
        ):
            out = await document_effects.after_publish(ctx)
            timing = server_timing_header(5, narrowed=False)
        assert not out.deferred
        work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements)
        runs.append((work, [p for p in timing.split(", ") if p.startswith("ch;")]))
    assert runs[0] == runs[1]


def test_an_outcome_without_a_mark_drops_it_from_its_lists_and_as_its_decision_mark() -> None:
    """The reply's filter (`AnchorOutcome.without`): a mark the request is not served
    leaves `marks_cleared`, `marks_open` and `decision_mark`, which words the decision
    warnings; the others stay, and no id leaves the outcome as it is."""
    left, own = _open_mark("s1", T0), _open_mark("s2", T0)
    outcome = AnchorOutcome(
        marks_cleared=_refs([left, own]), marks_open=_refs([left, own]), decision_mark=left
    )
    assert outcome.without(frozenset()) is outcome
    hidden = outcome.without({left.mark_id})
    assert [r.mark_id for r in hidden.marks_cleared] == [own.mark_id]
    assert [r.mark_id for r in hidden.marks_open] == [own.mark_id]
    assert hidden.decision_mark is None
    assert outcome.without({"other"}).decision_mark is left
