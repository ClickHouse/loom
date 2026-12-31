"""knowledge.list with `deleted_only` (`server.knowledge.app.deleted_documents`): the
page of deleted documents, why and by whom each was deleted, the decisions a restore
brings back, a privacy removal left out, and its cursor, over fakes of every read."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import CursorOrderChangedError, ValidationError
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import (
    copy_freshness,
    deleted_documents,
    document_reads,
    document_removals,
    document_state,
)
from server.knowledge.app.document_state import RemovalEvent
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import deletions, documents, source_exclusions
from server.knowledge.store import sources as source_store
from server.memory.app import decision_lineage
from server.memory.app.decision_lineage import RestorableCounts
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

NOW = datetime.now(UTC).replace(microsecond=0)
AT = (NOW - timedelta(days=2)).replace(tzinfo=None)
# The removal events as the server reads them, kept before a world fakes them.
_READ_EVENTS = document_state.removal_events


def doc(
    uri: str,
    *,
    at: datetime = AT,
    tags: tuple[str, ...] = (),
    doc_id: str = "",
    source_class: str = "",
    namespace: str = "eng",
) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": uri.removesuffix(".md"),
        "source_class": source_class,
        "description": "",
        "tags": list(tags),
        "ingested_at": at - timedelta(days=1),
        "deleted_at": at,
        "doc_id": doc_id or f"id-{uri}",
        "has_blob": False,
        "blob_size": 0,
        "blob_content_type": "",
        "original_filename": "",
        "source_link": "",
        "source_modified_at": "",
        "source_item_type": "",
        "ingested_format": "",
        "source_kind": "",
        "source_created_at": "",
    }


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: list[dict[str, Any]] = []
        self.records: dict[str, list[Removal]] = {}
        self.events: dict[str, RemovalEvent] = {}
        self.sources: list[Any] = []
        self.lists: dict[str, Any] = {}
        self.retirements: list[dict[str, Any]] = []
        self.counts: dict[str, RestorableCounts] = {}
        self.writer = True
        self.readable: set[str] = set()  # the other namespaces the caller reads
        self.page_calls: list[dict[str, Any]] = []
        self.retirement_reads = 0

        async def readable(org: str, ns: str, more: Any) -> list[str]:
            return [ns]

        async def withheld(org: str, nss: Any) -> Any:
            return SimpleNamespace(sql=None)

        async def list_deleted(org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
            self.page_calls.append(kw)
            rows = sorted(self.rows, key=lambda r: (r["deleted_at"], r["source_uri"]), reverse=True)
            if kw["before"] is not None:
                rows = [r for r in rows if (r["deleted_at"], r["source_uri"]) < kw["before"]]
            return [dict(r) for r in rows[: kw["limit"]]]

        async def records_of(org: str, ns: str, uris: Any) -> Any:
            return {u: self.records[u] for u in uris if u in self.records}

        async def counts(org: str, ns: str, deleted: Any) -> Any:
            return {u: self.counts[u] for u in deleted if u in self.counts}

        async def events(org: str, ns: str, deleted_at: Any) -> Any:
            return {k: self.events[k[1]] for k in deleted_at if k[1] in self.events}

        async def list_sources(org: str, ns: str, **kw: Any) -> list[Any]:
            return list(self.sources)

        async def read_lists(org: str, ns: str, names: Any) -> Any:
            return {n: self.lists[n] for n in names if n in self.lists}

        async def retirements(org: str, ns: str, names: Any, **kw: Any) -> Any:
            self.retirement_reads += 1
            return [r for r in self.retirements if r["source_name"] in names]

        async def in_scope(org: str, ns: str, role: Any = None, **kw: Any) -> bool:
            return self.writer if ns == "eng" else ns in self.readable

        monkeypatch.setattr(deleted_documents, "readable_namespaces", readable)
        monkeypatch.setattr(copy_freshness, "withheld", withheld)
        monkeypatch.setattr(documents, "list_deleted", list_deleted)
        monkeypatch.setattr(document_removals, "removed_records_of", records_of)
        monkeypatch.setattr(decision_lineage, "restorable_counts", counts)
        monkeypatch.setattr(document_state, "removal_events", events)
        monkeypatch.setattr(source_store, "list_sources", list_sources)
        monkeypatch.setattr(source_exclusions, "read", read_lists)
        monkeypatch.setattr(deletions, "retirements", retirements)
        monkeypatch.setattr(deleted_documents, "row_in_scope", in_scope)

    async def page(self, **over: Any) -> Any:
        out = await document_reads.handle_knowledge_list(
            KnowledgeListInput(org="acme", namespace="eng", deleted_only=True, **over)
        )
        rows = [{k: getattr(r, k) for k in type(r).model_fields} for r in out.rows]
        return SimpleNamespace(rows=rows, next_cursor=out.next_cursor)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _privacy(uri: str, doc_id: str) -> Removal:
    return Removal(
        removal_id="r",
        kind="privacy",
        cause="retention",
        state="removed",
        source_name="drive",
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id="",
        source_uri=uri,
        doc_id=doc_id,
    )


async def test_a_persons_delete_names_them_to_a_writer_only(world: _World) -> None:
    world.rows = [doc("q4.md")]
    world.events = {"q4.md": RemovalEvent("knowledge.delete", "human:ana", AT.replace(tzinfo=UTC))}
    world.counts = {
        "q4.md": RestorableCounts(
            retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",)
        )
    }
    (row,) = (await world.page()).rows
    assert (row["deleted_reason"], row["deleted_by"]) == ("person", "human:ana")
    assert (row["decisions_retired"], row["decisions_restorable"]) == (4, 3)
    assert row["decisions_restorable_ids"] == ["m1"]
    assert row["superseded"] is True and row["chunk_count"] == 0
    world.writer = False
    (row,) = (await world.page()).rows
    assert row["deleted_by"] == ""


async def test_a_copied_deleted_document_names_its_class(world: _World) -> None:
    """Fails when a deleted document copied from outside Loom is listed with no class, so
    the MCP fence cannot reach its title and preview, or when one that stores no class, or
    a class Loom does not know, names the stored class as it is."""
    world.rows = [
        doc("q4.md", source_class="imported"),
        doc("notes.md", source_class="asserted"),
        doc("old.md"),
        doc("odd.md", source_class="mirrored"),
    ]
    rows = (await world.page()).rows
    assert {r["source_uri"]: r["source_class"] for r in rows} == {
        "q4.md": "imported",
        "notes.md": "asserted",
        "old.md": "imported",
        "odd.md": "imported",
    }


async def test_a_moved_document_offers_no_decisions_to_restore(world: _World) -> None:
    """Fails when a moved document's retired decisions are offered to a restore, which the
    server refuses for a moved document: its decisions come back with a move back."""
    world.rows = [doc("q4.md")]
    world.events = {
        "q4.md": RemovalEvent("knowledge.move", "human:ana", AT.replace(tzinfo=UTC), "col-q3")
    }
    world.counts = {
        "q4.md": RestorableCounts(
            retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",)
        )
    }
    (row,) = (await world.page()).rows
    assert (row["deleted_reason"], row["moved_to"]) == ("moved", "")
    assert (row["decisions_retired"], row["decisions_restorable"]) == (4, 0)
    assert (row["decisions_restorable_until"], row["decisions_restorable_ids"]) == (None, [])
    # Where it went, the one place it is restored from, when the caller reads it.
    world.readable = {"col-q3"}
    (row,) = (await world.page()).rows
    assert row["moved_to"] == "col-q3"


async def test_a_document_removed_for_privacy_is_not_listed(world: _World) -> None:
    world.rows = [doc("gone.md", doc_id="d1"), doc("kept.md")]
    world.records = {"gone.md": [_privacy("gone.md", "d1")]}
    rows = (await world.page()).rows
    assert [r["source_uri"] for r in rows] == ["kept.md"]


async def test_a_copy_its_active_source_excludes_reads_excluded(world: _World) -> None:
    world.rows = [doc("calls.md", tags=("source:board-calls", "source-kind:design_doc"))]
    world.sources = [SimpleNamespace(name="board-calls", source_id="s1")]
    world.lists = {"board-calls": SimpleNamespace(source_id="s1", detail="")}

    def of_source(source_id: str, held_id: str, detail: str) -> list[Any]:
        return [SimpleNamespace(source_uri="calls.md")]

    import server.knowledge.app.deleted_documents as mod

    mod_of_source = mod.of_source
    try:
        mod.of_source = of_source  # type: ignore[assignment]
        (row,) = (await world.page()).rows
    finally:
        mod.of_source = mod_of_source  # type: ignore[assignment]
    assert (row["deleted_reason"], row["deleted_source"]) == ("excluded", "board-calls")


async def test_the_syncs_own_delete_names_nobody(world: _World) -> None:
    world.rows = [doc("old.md", tags=("source:drive",))]
    world.sources = [SimpleNamespace(name="drive", source_id="s1")]
    world.events = {
        "old.md": RemovalEvent("knowledge.delete", SYNC_WORKER_ACTOR, AT.replace(tzinfo=UTC))
    }
    (row,) = (await world.page()).rows
    assert (row["deleted_reason"], row["deleted_source"], row["deleted_by"]) == (
        "store_retired",
        "drive",
        "",
    )
    assert world.retirement_reads == 0  # every copy had its own event


async def test_a_copy_with_no_event_matches_its_sources_retirement(world: _World) -> None:
    world.rows = [doc("old.md", tags=("source:drive",))]
    world.sources = [SimpleNamespace(name="drive", source_id="s1")]
    world.retirements = [
        {
            "source_name": "drive",
            "reason": "expired",
            "actor": SYNC_WORKER_ACTOR,
            "ts": AT + timedelta(seconds=3),
        }
    ]
    (row,) = (await world.page()).rows
    assert (row["deleted_reason"], row["deleted_source"]) == ("copy_expired", "drive")


async def test_the_cursor_continues_after_the_last_row(world: _World) -> None:
    world.rows = [doc(f"{i}.md", at=AT - timedelta(minutes=i)) for i in range(3)]
    first = await world.page(limit=2)
    assert [r["source_uri"] for r in first.rows] == ["0.md", "1.md"] and first.next_cursor
    second = await world.page(limit=2, cursor=first.next_cursor)
    assert [r["source_uri"] for r in second.rows] == ["2.md"] and second.next_cursor is None
    with pytest.raises(ValidationError):  # a cursor of other prefixes
        await world.page(limit=2, cursor=first.next_cursor, uri_prefix=["docs/"])


async def test_an_ordinary_lists_cursor_says_the_order_changed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_reads, "list_cursor_reads", lambda cursor, org, nss: True)
    with pytest.raises(CursorOrderChangedError):
        await world.page(cursor="an-ordinary-cursor")


async def test_the_page_reads_inside_the_restore_window(world: _World) -> None:
    before = datetime.now(UTC)
    await world.page(uri_prefix=["docs/"], limit=5)
    (call,) = world.page_calls
    assert call["uri_prefixes"] == ["docs/"] and call["limit"] == 6
    assert (
        before - timedelta(days=89)
        <= call["window_start"]
        <= datetime.now(UTC) - timedelta(days=89)
    )


def _thirty_days(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The active recording source `calls`, with a 30-day retention."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import source_controls as controls_store

    sid = "11111111-2222-4333-8444-555555555555"
    world.sources = [
        KnowledgeSource(org="acme", namespace="eng", name="calls", kind="recording", source_id=sid)
    ]
    row = {
        "source_id": sid,
        "retention_days": 30,
        "retention_scope": "",
        "follow_store": 0,
        "recording_links": 0,
        "optout_reaction": "",
        "secret_policy": "",
        "secret_allow_patterns": [],
        "exclude_authors": ["answer_app"],
        "bot_threads_exclude": 0,
        "bot_threads_keep_channels": [],
        "bot_threads_keep_authors": [],
        "backfill_days": None,
        "disclosure": "",
        "version": 1,
    }

    async def read_controls(org: str, ns: str, names: Any) -> dict[str, Any]:
        return {"calls": row}

    monkeypatch.setattr(controls_store, "read_controls", read_controls)


async def test_a_copy_past_its_sources_retention_says_so(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _thirty_days(world, monkeypatch)
    old = (NOW - timedelta(days=40)).isoformat()
    young = (NOW - timedelta(days=3)).isoformat()
    world.rows = [
        doc("old.md", tags=("source:calls",)) | {"source_modified_at": old},
        doc("young.md", tags=("source:calls",)) | {"source_modified_at": young},
    ]
    rows = {r["source_uri"]: r for r in (await world.page()).rows}
    assert (rows["old.md"]["past_retention"], rows["old.md"]["retention_days"]) == (True, 30)
    assert not rows["young.md"]["past_retention"]


async def test_a_meetings_copy_is_past_retention_by_the_meetings_start(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the warning dates a meeting's copy by its transcript's completion while
    governance dates it by the meeting's start: a meeting that started before the cut-off
    and finished its transcript after it would be restored and deleted again unwarned. A
    copy that names no kind dates by its last change."""
    _thirty_days(world, monkeypatch)
    started = (NOW - timedelta(days=31)).isoformat()
    finished = (NOW - timedelta(days=29)).isoformat()
    straddles = {"source_created_at": started, "source_modified_at": finished}
    world.rows = [
        doc("meeting.md", tags=("source:calls",)) | straddles | {"source_kind": "recording"},
        doc("unnamed.md", tags=("source:calls",)) | straddles,
    ]
    rows = {r["source_uri"]: r for r in (await world.page()).rows}
    meeting = rows["meeting.md"]
    assert (meeting["past_retention"], meeting["retention_days"]) == (True, 30)
    assert not rows["unnamed.md"]["past_retention"]


async def test_an_unread_retention_answers_without_the_warning_and_says_so(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import source_controls as controls_store

    sid = "11111111-2222-4333-8444-555555555555"
    world.sources = [
        KnowledgeSource(org="acme", namespace="eng", name="calls", kind="recording", source_id=sid)
    ]
    old = (NOW - timedelta(days=40)).isoformat()
    world.rows = [doc("old.md", tags=("source:calls",)) | {"source_modified_at": old}]

    async def down(org: str, ns: str, names: Any) -> dict[str, Any]:
        raise RuntimeError("down")

    monkeypatch.setattr(controls_store, "read_controls", down)
    with degradations.scoped() as notes:
        [row] = (await world.page()).rows
    assert (row["past_retention"], row["retention_days"]) == (False, 0)
    assert notes == ["knowledge.list: retention_unread (RuntimeError)"]


def _audit(
    at: datetime, event_type: str, namespace: str, subject: dict[str, Any], actor: str
) -> str:
    """A row of `loom.audit_log` in the org `acme`."""
    ts = at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject) VALUES "
        f"('{ts}', '{event_type}', 'acme', '{namespace}', '{actor}', '{json.dumps(subject)}')"
    )


def _logged(monkeypatch: pytest.MonkeyPatch, *rows: str) -> None:
    """The removal events read by the server's statement over `rows`, the whole audit log."""
    local = LocalCH(ddl("audit_log"), *rows)
    monkeypatch.setattr(document_state, "removal_events", _READ_EVENTS)
    monkeypatch.setattr(deletions, "_default_client", lambda: local)


_SQL = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
_MS = timedelta(milliseconds=300)


def _why(rows: list[dict[str, Any]]) -> dict[str, tuple[str, str, str, int]]:
    """namespace -> the row's reason, who deleted it, where it went and its restorable
    decisions, for a page of one address."""
    return {
        r["namespace"]: (
            r["deleted_reason"],
            r["deleted_by"],
            r["moved_to"],
            r["decisions_restorable"],
        )
        for r in rows
    }


@_SQL
async def test_the_targets_row_and_the_shadows_row_each_read_their_own_removal(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the removal events are read by address over the namespace's row and its
    derived shadow's: the older tombstone picks one event for both, so the shadow's row, a
    labelled document a person deleted ten minutes after the namespace's document at its
    address moved, reads as moved, by the mover, to where the other document went."""
    later = AT + timedelta(minutes=10)
    world.rows = [doc("q4.md"), doc("q4.md", namespace="eng~derived", at=later)]
    world.readable = {"col-q3"}
    _logged(
        monkeypatch,
        _audit(
            AT + _MS,
            "knowledge.move",
            "col-q3",
            {"from_namespace": "eng", "source_uris": ["q4.md"]},
            "human:bo",
        ),
        _audit(later, "knowledge.delete", "eng", {"source_uri": "q4.md"}, "human:ana"),
    )
    assert _why((await world.page()).rows) == {
        "eng": ("moved", "human:bo", "col-q3", 0),
        "eng~derived": ("person", "human:ana", "", 0),
    }


@_SQL
async def test_a_shadow_rows_move_is_its_own_and_leaves_the_targets_row_as_it_is(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the derived shadow's row never reads its own move, or reads it by
    address: a declassification moved the shadow's document into the namespace, where a
    person deleted it ten minutes later. The shadow's row then reads as deleted by that
    person, not moved; read by address, the namespace's row would read as moved too, with
    no decision to restore."""
    later = AT + timedelta(minutes=10)
    world.rows = [doc("plan.md", namespace="eng~derived"), doc("plan.md", at=later)]
    world.counts = {
        "plan.md": RestorableCounts(
            retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",)
        )
    }
    _logged(
        monkeypatch,
        _audit(
            AT + _MS,
            "knowledge.move",
            "eng",
            {"from_namespace": "eng~derived", "source_uris": ["plan.md"]},
            "human:cy",
        ),
        _audit(later, "knowledge.delete", "eng", {"source_uri": "plan.md"}, "human:ana"),
    )
    assert _why((await world.page()).rows) == {
        "eng": ("person", "human:ana", "", 3),
        "eng~derived": ("moved", "human:cy", "eng", 0),
    }


@_SQL
async def test_a_shadow_row_the_caller_is_not_served_tells_nothing_of_its_removal(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the derived shadow's moves are read for every address of a page that
    holds a shadow row: the namespace's row then reads the move of the shadow's row at its
    address, which the caller is not served, as its own."""
    later = AT + timedelta(minutes=10)
    world.rows = [doc("plan.md", at=later), doc("notes.md", namespace="eng~derived")]
    world.counts = {
        "plan.md": RestorableCounts(
            retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",)
        )
    }
    _logged(
        monkeypatch,
        _audit(later, "knowledge.delete", "eng", {"source_uri": "plan.md"}, "human:ana"),
        # the move of the shadow's row at plan.md, which the caller is not served
        _audit(
            later + _MS,
            "knowledge.move",
            "eng",
            {"from_namespace": "eng~derived", "source_uris": ["plan.md"]},
            "human:cy",
        ),
        _audit(AT, "knowledge.delete", "eng", {"source_uri": "notes.md"}, "human:ana"),
    )
    rows = {(r["namespace"], r["source_uri"]): r for r in (await world.page()).rows}
    assert _why([rows["eng", "plan.md"]]) == {"eng": ("person", "human:ana", "", 3)}
    assert _why([rows["eng~derived", "notes.md"]]) == {
        "eng~derived": ("person", "human:ana", "", 0)
    }
