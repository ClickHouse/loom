"""knowledge.list with `deleted_only` (`server.knowledge.app.deleted_documents`): the
page of deleted documents, why and by whom each was deleted, the decisions a restore
brings back, a privacy removal left out, and its cursor, over fakes of every read."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import audit_label, label_scope, request_work
from server.core.cursors import decode_bound_key
from server.core.errors import BackendUnavailableError, CursorOrderChangedError, ValidationError
from server.core.naming import shadow_of
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import (
    copy_freshness,
    deleted_documents,
    document_reads,
    document_removals,
    document_state,
)
from server.knowledge.app.document_state import RemovalEvent
from server.knowledge.domain.deleted_reasons import RETIREMENT_MATCH
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import deletions, documents, source_exclusions
from server.knowledge.store import sources as source_store
from server.memory.app import decision_lineage, filled_pages
from server.memory.app.decision_lineage import RestorableCounts
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

NOW = datetime.now(UTC).replace(microsecond=0)
SHADOW = shadow_of("eng")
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
        # The records filed under the namespace's derived shadow, and the names read.
        self.shadow_records: dict[str, list[Removal]] = {}
        self.record_reads: list[str] = []
        self.events: dict[str, RemovalEvent] = {}
        self.sources: list[Any] = []
        self.lists: dict[str, Any] = {}
        self.retirements: list[dict[str, Any]] = []
        self.counts: dict[str, RestorableCounts] = {}
        self.writer = True
        self.readable: set[str] = set()  # the other namespaces the caller reads
        self.page_calls: list[dict[str, Any]] = []
        self.retirement_reads = 0
        # whether the request held its store figures back at each page and records read
        self.held: list[bool] = []

        async def readable(org: str, ns: str, more: Any) -> list[str]:
            return [ns]

        async def withheld(org: str, nss: Any) -> Any:
            return SimpleNamespace(sql=None)

        async def list_deleted(org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
            self.page_calls.append(kw)
            self.held.append(request_work.store_parts_withheld())
            rows = sorted(self.rows, key=lambda r: (r["deleted_at"], r["source_uri"]), reverse=True)
            if kw["before"] is not None:
                rows = [r for r in rows if (r["deleted_at"], r["source_uri"]) < kw["before"]]
            return [dict(r) for r in rows[: kw["limit"]]]

        async def records_of(org: str, ns: str, uris: Any) -> Any:
            self.held.append(request_work.store_parts_withheld())
            # the real read refuses more addresses than this
            assert len(set(uris)) <= document_removals.MAX_ADDRESSES
            self.record_reads.append(ns)
            held = {"eng": self.records, SHADOW: self.shadow_records}.get(ns, {})
            return {u: held[u] for u in uris if u in held}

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


async def test_a_shadow_document_removed_for_privacy_is_not_listed(world: _World) -> None:
    """Fails when a deleted document stored in the namespace's derived shadow, which the
    page lists to a reader of its label, is listed once removed for privacy: its record is
    filed under the name it is stored under, the shadow, as its tombstone, its purge and
    its Postgres head are, and the page read the records under the namespace alone."""
    world.rows = [
        doc("gone.md", doc_id="d1", namespace=SHADOW),
        doc("kept.md", doc_id="d2", namespace=SHADOW),
        doc("old.md", doc_id="d3"),
        doc("notes.md", doc_id="d4"),
    ]
    world.shadow_records = {"gone.md": [_privacy("gone.md", "d1")]}
    world.records = {"old.md": [_privacy("old.md", "d3")]}
    rows = (await world.page()).rows
    assert sorted((r["namespace"], r["source_uri"]) for r in rows) == [
        ("eng", "notes.md"),
        (SHADOW, "kept.md"),
    ]
    # One read under each name the page holds; a page of the namespace's alone reads it.
    assert sorted(world.record_reads) == ["eng", SHADOW]
    world.rows, world.record_reads = [doc("notes.md")], []
    await world.page()
    assert world.record_reads == ["eng"]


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


# The scope a deleted-documents cursor of `eng` with no prefix is bound to.
_SCOPE = ["knowledge.list:deleted", "acme", "eng"]


def _opened(cursor: str) -> Any:
    """The (deleted_at, address) a deleted-documents cursor of `eng` holds."""
    return json.loads(decode_bound_key(cursor, _SCOPE))


def _hidden(world: _World, *uris: str) -> None:
    """`uris` as documents removed for privacy, each by its own record."""
    world.records.update({u: [_privacy(u, f"id-{u}")] for u in uris})


# A document removed for privacy between two rows served.
_GONE = AT - timedelta(minutes=1)
_C_AT = AT - timedelta(minutes=2)


def _one_removed(world: _World) -> None:
    world.rows = [
        doc("a.md"),
        doc("drive/salary-review.docx", at=_GONE),
        doc("c.md", at=_C_AT),
        doc("d.md", at=AT - timedelta(minutes=3)),
    ]
    _hidden(world, "drive/salary-review.docx")


async def test_a_page_reads_past_a_row_removed_for_privacy_to_a_full_page(world: _World) -> None:
    """Fails when the page is cut before the privacy filter: a document removed for privacy
    on the page leaves it short while its cursor says more follow. The page reads on until
    it holds `limit` rows."""
    _one_removed(world)
    first = await world.page(limit=2)
    assert [r["source_uri"] for r in first.rows] == ["a.md", "c.md"] and first.next_cursor
    second = await world.page(limit=2, cursor=first.next_cursor)
    assert [r["source_uri"] for r in second.rows] == ["d.md"] and second.next_cursor is None


async def test_a_cursor_stands_at_a_row_served_not_at_one_removed_for_privacy(
    world: _World,
) -> None:
    """Fails when the page reads `limit + 1` rows, leaves such a document out of the first
    `limit`, and cuts the cursor at the last of those `limit`, which can be that document
    removed for privacy, whose address and deletion time the cursor spells to every reader
    of the namespace. The cursor stands at the last row the page serves."""
    _one_removed(world)
    cursor = (await world.page(limit=2)).next_cursor
    assert cursor
    raw = base64.urlsafe_b64decode(cursor)
    assert b"salary-review" not in raw and f"{_GONE:%Y-%m-%dT%H:%M}".encode() not in raw
    assert _opened(cursor) == [_C_AT.replace(tzinfo=UTC).isoformat(), "c.md"]


async def test_a_page_of_rows_removed_for_privacy_answers_a_full_page_or_none(
    world: _World,
) -> None:
    """Fails when a page of documents removed for privacy answers no row and a cursor:
    the page reads on past them to the rows that follow, and answers none, with no cursor,
    when none follows."""
    hidden = [f"h{i}.md" for i in range(3)]
    world.rows = [doc(u, at=AT - timedelta(seconds=i)) for i, u in enumerate(hidden)]
    world.rows += [doc(u, at=AT - timedelta(minutes=i + 1)) for i, u in enumerate(["a.md", "b.md"])]
    _hidden(world, *hidden)
    page = await world.page(limit=2)
    assert [r["source_uri"] for r in page.rows] == ["a.md", "b.md"] and page.next_cursor is None
    world.rows = world.rows[:3]
    page = await world.page(limit=2)
    assert page.rows == [] and page.next_cursor is None


async def test_a_read_past_a_row_removed_for_privacy_reads_its_records_in_parts(
    world: _World,
) -> None:
    """Fails when a read past a document removed for privacy names more addresses in one
    records read than that read takes (`document_removals.MAX_ADDRESSES`): a page of 500
    that one such document leaves short asks for 1,002 rows and gets 1,001, and the
    records read refuses them, a 500 that only that hidden document brings."""
    world.rows = [doc("hidden.md")]
    world.rows += [doc(f"{i:04}.md", at=AT - timedelta(seconds=i + 1)) for i in range(1501)]
    _hidden(world, "hidden.md")
    page = await world.page(limit=500)
    assert [r["source_uri"] for r in page.rows] == [f"{i:04}.md" for i in range(500)]
    assert page.next_cursor and _opened(page.next_cursor)[1] == "0499.md"


async def test_a_row_removed_for_privacy_in_a_later_part_of_the_records_read_is_left_out(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the records of a read are kept from one of its parts alone: with parts
    of two addresses, the read of `g`, `a`, `b` and `h` takes `g`'s records in its first
    part and `h`'s in its second, and either document, both removed for privacy, would be
    listed if its part were lost."""
    monkeypatch.setattr(document_removals, "MAX_ADDRESSES", 2)
    uris = ["g.md", "a.md", "b.md", "h.md", "d.md"]
    world.rows = [doc(u, at=AT - timedelta(minutes=i)) for i, u in enumerate(uris)]
    _hidden(world, "g.md", "h.md")
    page = await world.page(limit=3)
    assert [r["source_uri"] for r in page.rows] == ["a.md", "b.md", "d.md"]
    assert page.next_cursor is None


async def test_a_page_that_finds_no_row_after_its_last_within_the_scan_bound_refuses(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page reads past documents removed for privacy without a bound, or
    answers short past it: with the bound patched to 8 rows, a page of one over `a.md` and
    20 such documents after it refuses with 503, although it found `a.md`, since no row
    after it was found within the bound. With the bound as it stands, the same list
    answers `a.md` alone and no cursor."""
    hidden = [f"h{i:02}.md" for i in range(20)]
    world.rows = [doc("a.md")]
    world.rows += [doc(u, at=AT - timedelta(seconds=i + 1)) for i, u in enumerate(hidden)]
    _hidden(world, *hidden)
    page = await world.page(limit=1)
    assert [r["source_uri"] for r in page.rows] == ["a.md"] and page.next_cursor is None
    monkeypatch.setattr(filled_pages, "_PAGE_SCAN_MAX", 8)
    with pytest.raises(BackendUnavailableError, match=r"knowledge\.list"):
        await world.page(limit=1)


@pytest.mark.parametrize("hidden", [True, False], ids=["a row hidden", "none hidden"])
async def test_a_page_holds_its_store_figures_back(world: _World, hidden: bool) -> None:
    """Fails when a page reads with its store figures, at its first read or any after: the
    statements and bytes of the reads past documents removed for privacy would tell a page
    that read past such documents from one that read none, in `Server-Timing` and the
    ledger row, so every page holds them back before it reads, whether one was left out or
    not."""
    world.rows = [doc("a.md"), doc("b.md", at=AT - timedelta(minutes=1))]
    if hidden:
        _hidden(world, "a.md")
    with request_work.bind(request_work.RequestWork()):
        await world.page(limit=1)
    assert world.held and all(world.held)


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
        "bot_threads_keep_channel_prefixes": [],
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


def _audited(monkeypatch: pytest.MonkeyPatch, audit: list[tuple[str, RemovalEvent]]) -> None:
    """The events read as `deletions.removal_events` takes them from `audit`, the audit rows
    of calls at each address: a move from `MOVE_ROW_SLACK` before the row's tombstone
    until `MOVE_ROW_MAX` after it, for the target's row, which each move here left, else
    the newest delete from `RETIREMENT_MATCH` before it on. A delete's row is filed under
    the namespace asked for and names no stored name, so a target's row and a shadow's row
    at one address read the same delete rows."""

    def counts(event: RemovalEvent, at: datetime) -> bool:
        if event.event_type == "knowledge.move":
            return at - deletions.MOVE_ROW_SLACK <= event.ts <= at + deletions.MOVE_ROW_MAX
        return event.ts >= at - RETIREMENT_MATCH

    async def events(org: str, ns: str, deleted_at: Any) -> Any:
        assert ns == "eng"
        out = {}
        for (name, uri), at in deleted_at.items():
            fits = [
                e
                for u, e in audit
                if u == uri
                and counts(e, at)
                and (e.event_type != "knowledge.move" or name == "eng")
            ]
            if fits:
                out[name, uri] = max(fits, key=lambda e: (e.event_type == "knowledge.move", e.ts))
        return out

    monkeypatch.setattr(document_state, "removal_events", events)


async def test_a_target_row_and_a_shadow_row_at_one_address_each_take_their_own_event(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document moved from the target to `ops`, and one deleted by a person from its
    derived shadow an hour later, at the same address: the target's row is `moved` and the
    shadow's names the person whose delete removed it. Fails when the events are read
    once for the address, at the older row's time: both rows take the move, which the
    shadow's own time is past; and when they are read for each name but keyed by the
    address: the shadow's read, the last, gives both rows bo's delete."""
    at = AT.replace(tzinfo=UTC)
    later = at + timedelta(hours=1)
    _audited(
        monkeypatch,
        [
            ("q4.md", RemovalEvent("knowledge.move", "human:ana", at, moved_to="ops")),
            ("q4.md", RemovalEvent("knowledge.delete", "human:bo", later)),
        ],
    )
    world.readable = {"ops"}
    world.rows = [doc("q4.md"), doc("q4.md", at=AT + timedelta(hours=1), namespace=SHADOW)]
    rows = {r["namespace"]: r for r in (await world.page()).rows}
    target, shadow = rows["eng"], rows[SHADOW]
    assert (target["deleted_reason"], target["moved_to"]) == ("moved", "ops")
    assert (shadow["deleted_reason"], shadow["deleted_by"]) == ("person", "human:bo")


async def test_the_older_of_two_deletes_at_one_address_names_no_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document deleted by bo from the derived shadow, and one deleted by ana from the
    target an hour later, at the same address: the shadow's row, read from its own time,
    finds ana's delete as the newest, which came at the target's deletion, so it names no
    one rather than ana; the target's names ana. Fails when the older row keeps an event
    of a later removal of the newer row."""
    at = AT.replace(tzinfo=UTC)
    earlier = at - timedelta(hours=1)
    _audited(
        monkeypatch,
        [
            ("q4.md", RemovalEvent("knowledge.delete", "human:bo", earlier)),
            ("q4.md", RemovalEvent("knowledge.delete", "human:ana", at)),
        ],
    )
    world.rows = [doc("q4.md"), doc("q4.md", at=AT - timedelta(hours=1), namespace=SHADOW)]
    rows = {r["namespace"]: r for r in (await world.page()).rows}
    target, shadow = rows["eng"], rows[SHADOW]
    assert (target["deleted_reason"], target["deleted_by"]) == ("person", "human:ana")
    assert (shadow["deleted_reason"], shadow["deleted_by"]) == ("", "")


async def test_one_delete_of_both_rows_at_one_address_names_its_person_on_both(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One `knowledge.delete` by ana that removed the target's document and the shadow's at
    one address, both tombstoned at its time, with its one audit row stamped then: both
    rows name ana. Fails when the older row drops an event that came at the newer row's
    deletion but within `RETIREMENT_MATCH` of its own, which is the same call's."""
    at = AT.replace(tzinfo=UTC)
    _audited(monkeypatch, [("q4.md", RemovalEvent("knowledge.delete", "human:ana", at))])
    world.rows = [doc("q4.md"), doc("q4.md", namespace=SHADOW)]
    rows = {r["namespace"]: r for r in (await world.page()).rows}
    named = {ns: (r["deleted_reason"], r["deleted_by"]) for ns, r in rows.items()}
    assert named == {"eng": ("person", "human:ana"), SHADOW: ("person", "human:ana")}


async def test_a_shadow_row_at_a_target_rows_address_takes_none_of_its_retention(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy of a source whose retention has passed it, deleted from the target, and a
    document deleted from its derived shadow at the same address: only the target's row
    says it is past retention. Fails when the retention is keyed by the address alone:
    the shadow's row takes the target's warning."""
    _thirty_days(world, monkeypatch)
    old = (NOW - timedelta(days=40)).isoformat()
    world.rows = [
        doc("q4.md", tags=("source:calls",)) | {"source_modified_at": old},
        doc("q4.md", at=AT - timedelta(hours=1), namespace=SHADOW),
    ]
    rows = {r["namespace"]: r for r in (await world.page()).rows}
    target, shadow = rows["eng"], rows[SHADOW]
    assert (target["past_retention"], target["retention_days"]) == (True, 30)
    assert not shadow["past_retention"]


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


class _AuditCH(LocalCH):
    """A `LocalCH` that answers an audit row's `ts` as a datetime, as the server's client
    reads a `DateTime64` back, so the events read ranks rows by their time."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        return [r | {"ts": datetime.fromisoformat(r["ts"])} if "ts" in r else r for r in rows]


def _logged(monkeypatch: pytest.MonkeyPatch, *rows: str) -> None:
    """The removal events read by the server's statement over `rows`, the whole audit log."""
    local = _AuditCH(ddl("audit_log"), *rows)
    monkeypatch.setattr(document_state, "removal_events", _READ_EVENTS)
    monkeypatch.setattr(deletions, "_default_client", lambda: local)


_SQL = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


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


# The label of a document in the derived shadow, as an audit row of its delete stores it.
_LABELLED = [
    {
        "namespace": "eng~derived",
        "label_set_id": 21,
        "input_namespaces": ["hr"],
        "reach_removed": [],
    }
]


def _judged(monkeypatch: pytest.MonkeyPatch, *, admitted: bool) -> None:
    """Whether the caller's label scope admits the shadow's label, as `audit_label.served`
    answers for an audit row that carries it."""

    async def served(org: str, subjects: Any) -> list[bool]:
        return [admitted for _ in subjects]

    monkeypatch.setattr(audit_label, "served", served)


def _bulk_delete(at: datetime) -> str:
    """Bo's `knowledge.bulk_delete` of `a.md` and `b.md`, a labelled document stored in the
    derived shadow: its one audit row names both addresses and carries b's label."""
    return _audit(
        at,
        "knowledge.bulk_delete",
        "eng",
        {"source_uris": ["a.md", "b.md"], audit_label.FIELD: _LABELLED},
        "human:bo",
    )


@_SQL
@pytest.mark.parametrize(
    ("admitted", "by"),
    [(True, "human:bo"), (False, "human:ana")],
    ids=["label served", "label not served"],
)
async def test_a_delete_row_whose_label_the_caller_is_not_served_counts_for_no_row(
    world: _World, monkeypatch: pytest.MonkeyPatch, admitted: bool, by: str
) -> None:
    """Fails when the events read ignores the labels an audit row carries: ana deleted
    `a.md`, and ten minutes later bo's bulk delete of `a.md` and the labelled `b.md` found
    `a.md` gone and removed `b.md`. A writer outside b's label lists `a.md` and reads it as
    deleted by bo, from an audit row `audit.list` withholds from them, and not by ana. A
    writer served the label reads the newest delete of the rows it is served, bo's."""
    world.rows = [doc("a.md")]
    world.counts = {
        "a.md": RestorableCounts(
            retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",)
        )
    }
    _judged(monkeypatch, admitted=admitted)
    _logged(
        monkeypatch,
        _audit(AT, "knowledge.delete", "eng", {"source_uri": "a.md"}, "human:ana"),
        _bulk_delete(AT + timedelta(minutes=10)),
    )
    assert _why((await world.page()).rows) == {"eng": ("person", by, "", 3)}


@_SQL
async def test_a_document_a_withheld_bulk_delete_removed_names_no_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the events read ignores the labels an audit row carries: bo's bulk delete
    removed `a.md` and the labelled `b.md`, and its one audit row carries b's label. A
    writer outside that label lists `a.md` and reads it as deleted by bo, from an audit row
    `audit.list` withholds from them; it reads no one, as if no delete had happened."""
    world.rows = [doc("a.md")]
    world.counts = {
        "a.md": RestorableCounts(
            retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",)
        )
    }
    _judged(monkeypatch, admitted=False)
    _logged(monkeypatch, _bulk_delete(AT + timedelta(milliseconds=300)))
    assert _why((await world.page()).rows) == {"eng": ("", "", "", 3)}


@_SQL
@pytest.mark.parametrize("admitted", [True, False], ids=["label served", "label not served"])
async def test_a_row_whose_events_carry_more_label_lists_than_the_bound_reads_none(
    world: _World, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """Fails when a row whose candidate events carry more label lists than
    `deletions.LABEL_LISTS_MAX` is answered from the lists the read kept: whether the
    caller's event is among them then turns on rows the caller may not be served. Past the
    bound the row reads as one with no event, whatever the caller's label scope."""
    monkeypatch.setattr(deletions, "LABEL_LISTS_MAX", 1)
    world.rows = [doc("a.md")]
    _judged(monkeypatch, admitted=admitted)
    _logged(
        monkeypatch,
        _audit(AT, "knowledge.delete", "eng", {"source_uri": "a.md"}, "human:ana"),
        _bulk_delete(AT + timedelta(minutes=10)),
    )
    assert _why((await world.page()).rows) == {"eng": ("", "", "", 0)}


@_SQL
@pytest.mark.parametrize("per_item", [True, False], ids=["per-item set", "plain set"])
async def test_a_shown_delete_row_of_a_per_item_set_marks_the_answer(
    world: _World, monkeypatch: pytest.MonkeyPatch, per_item: bool
) -> None:
    """Fails when the deleted list shows who deleted a row from a delete row whose label
    set the caller's scope reads through items, here bo's bulk delete that also removed
    the labelled `b.md`, and does not mark the answer as one that read a mirror
    (`audit_label.answered`), as a reader that shows audit rows marks it: the answer's
    `Server-Timing` then keeps its store parts. A plain set marks nothing."""

    async def load(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={"eng~derived": (21,)},
            per_item={"eng~derived": frozenset({21})} if per_item else {},
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    world.rows = [doc("a.md")]
    _logged(monkeypatch, _bulk_delete(AT + timedelta(milliseconds=300)))
    with request_work.bind(request_work.RequestWork()):
        rows = (await world.page()).rows
        marked = request_work.mirror_marked()
    assert _why(rows) == {"eng": ("person", "human:bo", "", 0)}
    assert marked is per_item


@_SQL
async def test_a_listed_shadow_row_reads_no_move_of_the_namespaces_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row's events take every move of its address: a call moved the
    namespace's `a.md` to `col-q3`, and a delete of `a.md` in the same second removed the
    labelled copy in the derived shadow, which the list shows as the address's newest
    row. The move's own row lands inside the shadow row's window and outranks bo's delete,
    so the row reads as moved, by the mover, to where the other document went."""
    world.rows = [doc("a.md", namespace=SHADOW)]
    world.readable = {"col-q3"}
    _judged(monkeypatch, admitted=True)
    _logged(
        monkeypatch,
        _audit(
            AT + timedelta(milliseconds=300),
            "knowledge.move",
            "col-q3",
            {"from_namespace": "eng", "source_uris": ["a.md"]},
            "human:cy",
        ),
        _audit(
            AT + timedelta(milliseconds=700),
            "knowledge.delete",
            "eng",
            {"source_uri": "a.md", audit_label.FIELD: _LABELLED},
            "human:bo",
        ),
    )
    assert _why((await world.page()).rows) == {SHADOW: ("person", "human:bo", "", 0)}
