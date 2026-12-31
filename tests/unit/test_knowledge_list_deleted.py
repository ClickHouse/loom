"""knowledge.list with `deleted_only` (`server.knowledge.app.deleted_documents`): the
page of deleted documents, why and by whom each was deleted, the decisions a restore
brings back, a privacy removal left out, and its cursor, over fakes of every read."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import audit_label, label_scope, request_work
from server.core.cursors import decode_bound_key, encode_bound_key, open_bound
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
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

NOW = datetime.now(UTC).replace(microsecond=0)
AT = (NOW - timedelta(days=2)).replace(tzinfo=None)
# The removal events, the page and the address read as the server runs them, kept before a
# world fakes them.
_READ_EVENTS = document_state.removal_events
_READ_PAGE = documents.list_deleted
_READ_ADDRESSES = documents.addresses_deleted_at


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


def _place(row: dict[str, Any]) -> tuple[datetime, str, str]:
    """A deleted row's place in the page's order, as a cursor bounds it."""
    return row["deleted_at"], row["source_uri"], row["namespace"]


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
        # whether the request held its store figures back at each page and records read
        self.held: list[bool] = []

        async def readable(org: str, ns: str, more: Any) -> list[str]:
            return [ns]

        async def withheld(org: str, nss: Any) -> Any:
            return SimpleNamespace(sql=None)

        async def list_deleted(org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
            self.page_calls.append(kw)
            self.held.append(request_work.store_parts_withheld())
            # the page's order: deletion, address, then the name, each descending
            rows = sorted(self.rows, key=_place, reverse=True)
            if kw["before"] is not None:
                rows = [r for r in rows if _place(r) < kw["before"]]
            return [dict(r) for r in rows[: kw["limit"]]]

        async def addresses_deleted_at(org: str, ns: str, uris: Any, **kw: Any) -> Any:
            # the address's newest tombstone, whichever page holds it, as the read has it
            return {
                u: max(r["deleted_at"] for r in self.rows if r["source_uri"] == u)
                for u in uris
                if any(r["source_uri"] == u for r in self.rows)
            }

        async def records_of(org: str, ns: str, uris: Any) -> Any:
            self.held.append(request_work.store_parts_withheld())
            # the real read refuses more addresses than this
            assert len(set(uris)) <= document_removals.MAX_ADDRESSES
            return {u: self.records[u] for u in uris if u in self.records}

        async def counts(org: str, ns: str, deleted: Any) -> Any:
            return {u: self.counts[u] for u in deleted if u in self.counts}

        async def events(org: str, ns: str, deleted_at: Any, **kw: Any) -> Any:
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
        monkeypatch.setattr(documents, "addresses_deleted_at", addresses_deleted_at)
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


# The scope a deleted-documents cursor of `eng` with no prefix is bound to, in either form.
_SCOPE = ["knowledge.list:deleted", "acme", "eng"]


def _opened(cursor: str) -> Any:
    """The position a sealed deleted-documents cursor of `eng` holds."""
    return open_bound(deleted_documents._PURPOSE, _SCOPE, cursor)[0]


def _hidden(world: _World, *uris: str) -> None:
    """`uris` as documents removed for privacy, each by its own record."""
    world.records.update({u: [_privacy(u, f"id-{u}")] for u in uris})


async def test_a_page_reads_past_a_row_removed_for_privacy_and_its_cursor_stands_at_a_row_served(
    world: _World,
) -> None:
    """Fails when the page is cut before the privacy filter: a document removed for privacy
    on the page leaves it short while its cursor says more follow, and the cursor stands at
    the last row read, that document, whose address and deletion time a readable cursor
    spells. The page reads on until it holds `limit` rows, and its cursor, sealed, stands
    at the last row it serves."""
    gone = AT - timedelta(minutes=1)
    world.rows = [
        doc("a.md"),
        doc("drive/salary-review.docx", at=gone),
        doc("c.md", at=AT - timedelta(minutes=2)),
        doc("d.md", at=AT - timedelta(minutes=3)),
    ]
    _hidden(world, "drive/salary-review.docx")
    first = await world.page(limit=2)
    assert [r["source_uri"] for r in first.rows] == ["a.md", "c.md"] and first.next_cursor
    raw = base64.urlsafe_b64decode(first.next_cursor)
    assert b"salary-review" not in raw and f"{gone:%Y-%m-%dT%H:%M}".encode() not in raw
    assert _opened(first.next_cursor)[1:] == ["c.md", 0]
    second = await world.page(limit=2, cursor=first.next_cursor)
    assert [r["source_uri"] for r in second.rows] == ["d.md"] and second.next_cursor is None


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
    assert _opened(page.next_cursor)[1:] == ["0499.md", 0]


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


async def test_a_trimmed_reply_that_ends_between_the_two_rows_of_one_delete_continues_with_the_second(
    world: _World,
) -> None:
    """A reply cut after its first row (`_row_cursor`, the cursor of a trimmed reply's
    next call) between the shadow's row and the namespace's at one address continues with
    the namespace's row."""
    world.rows = [doc("a.md", namespace="eng~derived"), doc("a.md")]
    out = await deleted_documents.list_deleted(
        KnowledgeListInput(org="acme", namespace="eng", deleted_only=True)
    )
    assert [(r.namespace, r.source_uri) for r in out.rows] == [
        ("eng~derived", "a.md"),
        ("eng", "a.md"),
    ]
    assert out._row_cursor is not None
    rest = await world.page(cursor=out._row_cursor(0))
    assert [(r["namespace"], r["source_uri"]) for r in rest.rows] == [("eng", "a.md")]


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


async def test_a_cursor_tells_the_two_rows_apart_and_the_other_build_refuses_it(
    world: _World,
) -> None:
    """The cursor of a page that ends on the derived shadow's row holds a flag for it,
    never the shadow's name. A build that reads only the readable (deletion time, address)
    form refuses it as one it did not issue, a 422, and does not take it for an ordinary
    list's."""
    world.rows = [doc("a.md", namespace="eng~derived"), doc("a.md")]
    first = await world.page(limit=1)
    assert [r["namespace"] for r in first.rows] == ["eng~derived"] and first.next_cursor
    assert _opened(first.next_cursor) == [AT.replace(tzinfo=UTC).isoformat(), "a.md", 1]
    with pytest.raises(ValidationError):
        decode_bound_key(first.next_cursor, _SCOPE)
    assert not document_reads.list_cursor_reads(first.next_cursor, "acme", ["eng"])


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


# The label the derived shadow's row carries, as an audit row of its delete stores it.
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


@_SQL
async def test_a_delete_row_counts_for_a_row_only_until_the_other_rows_later_tombstone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete row counts for a row past the later tombstone of the other row
    at its address: ana deleted the namespace's document, a labelled write stored one at
    the address in the derived shadow since, and bo deleted that one ten minutes later.
    The namespace's row then reads bo's delete, the newest of its address, and so it does
    on a page of its own, after the page that holds the shadow's row."""
    later = AT + timedelta(minutes=10)
    world.rows = [doc("a.md"), doc("a.md", namespace="eng~derived", at=later)]
    _judged(monkeypatch, admitted=True)
    _logged(
        monkeypatch,
        _audit(AT, "knowledge.delete", "eng", {"source_uri": "a.md"}, "human:ana"),
        _audit(
            later,
            "knowledge.delete",
            "eng",
            {"source_uri": "a.md", audit_label.FIELD: _LABELLED},
            "human:bo",
        ),
    )
    want = {"eng": ("person", "human:ana", "", 0), "eng~derived": ("person", "human:bo", "", 0)}
    assert _why((await world.page()).rows) == want
    first = await world.page(limit=1)
    second = await world.page(limit=1, cursor=first.next_cursor)
    assert _why([*first.rows, *second.rows]) == want


@_SQL
async def test_a_row_a_labelled_write_removed_reads_no_later_delete_of_the_other_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespace's row, removed with no audit row of its own when a labelled
    write stored a document at its address in the derived shadow, reads bo's delete of that
    shadow document ten minutes later as its own."""
    later = AT + timedelta(minutes=10)
    world.rows = [doc("a.md"), doc("a.md", namespace="eng~derived", at=later)]
    _judged(monkeypatch, admitted=True)
    _logged(
        monkeypatch,
        _audit(
            later,
            "knowledge.delete",
            "eng",
            {"source_uri": "a.md", audit_label.FIELD: _LABELLED},
            "human:bo",
        ),
    )
    assert _why((await world.page()).rows) == {
        "eng": ("", "", "", 0),
        "eng~derived": ("person", "human:bo", "", 0),
    }


@_SQL
async def test_a_delete_row_whose_label_the_caller_is_not_served_counts_for_no_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the events read ignores the labels an audit row carries: bo, whose label
    scope admits the derived shadow's label, deleted the shadow's document at an address
    whose namespace document ana had deleted. A writer outside that label, who lists the
    namespace's row alone, reads it as deleted by bo, from an audit row `audit.list`
    withholds from them, and not by ana."""
    later = AT + timedelta(minutes=10)
    world.rows = [doc("a.md")]
    world.counts = {
        "a.md": RestorableCounts(
            retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",)
        )
    }
    _judged(monkeypatch, admitted=False)
    _logged(
        monkeypatch,
        _audit(AT, "knowledge.delete", "eng", {"source_uri": "a.md"}, "human:ana"),
        _audit(
            later,
            "knowledge.delete",
            "eng",
            {"source_uri": "a.md", audit_label.FIELD: _LABELLED},
            "human:bo",
        ),
    )
    assert _why((await world.page()).rows) == {"eng": ("person", "human:ana", "", 3)}


@_SQL
@pytest.mark.parametrize("admitted", [True, False], ids=["label served", "label not served"])
async def test_a_row_whose_events_carry_more_label_sets_than_the_bound_reads_none(
    world: _World, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """Fails when a row whose candidate events carry more label sets than
    `deletions.LABEL_SETS_MAX` is answered from the sets the read kept: whether the
    caller's event is among them then turns on rows the caller may not be served. Past the
    bound the row reads as one with no event, whatever the caller's label scope."""
    monkeypatch.setattr(deletions, "LABEL_SETS_MAX", 1)
    world.rows = [doc("a.md")]
    _judged(monkeypatch, admitted=admitted)
    _logged(
        monkeypatch,
        _audit(AT, "knowledge.delete", "eng", {"source_uri": "a.md"}, "human:ana"),
        _audit(
            AT + timedelta(minutes=10),
            "knowledge.delete",
            "eng",
            {"source_uri": "a.md", audit_label.FIELD: _LABELLED},
            "human:bo",
        ),
    )
    assert _why((await world.page()).rows) == {"eng": ("", "", "", 0)}


@_SQL
@pytest.mark.parametrize("per_item", [True, False], ids=["per-item set", "plain set"])
async def test_a_shown_delete_row_of_a_per_item_set_marks_the_answer(
    world: _World, monkeypatch: pytest.MonkeyPatch, per_item: bool
) -> None:
    """Fails when the deleted list shows who deleted a row from a delete row whose label
    set the caller's scope reads through items and does not mark the answer as one that
    read a mirror (`audit_label.answered`), as a reader that shows audit rows marks it:
    the answer's `Server-Timing` then keeps its store parts. A plain set marks nothing."""

    async def load(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={"eng~derived": (21,)},
            per_item={"eng~derived": frozenset({21})} if per_item else {},
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    world.rows = [doc("a.md")]
    _logged(
        monkeypatch,
        _audit(
            AT,
            "knowledge.delete",
            "eng",
            {"source_uri": "a.md", audit_label.FIELD: _LABELLED},
            "human:bo",
        ),
    )
    with request_work.bind(request_work.RequestWork()):
        rows = (await world.page()).rows
        marked = request_work.mirror_marked()
    assert _why(rows) == {"eng": ("person", "human:bo", "", 0)}
    assert marked is per_item


@_SQL
async def test_one_delete_of_both_rows_counts_for_both(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the other row's later tombstone bounds a delete row however close it is:
    one `knowledge.delete` removes the namespace's document and the derived shadow's a
    moment apart and writes one row after both, which would then count for the later row
    alone."""
    world.rows = [doc("a.md"), doc("a.md", namespace="eng~derived", at=AT + timedelta(seconds=1))]
    _logged(
        monkeypatch,
        _audit(
            AT + timedelta(seconds=1) + _MS,
            "knowledge.delete",
            "eng",
            {"source_uri": "a.md"},
            "human:ana",
        ),
    )
    assert _why((await world.page()).rows) == {
        "eng": ("person", "human:ana", "", 0),
        "eng~derived": ("person", "human:ana", "", 0),
    }


def _stored(namespace: str, uri: str, deleted: datetime, label_set_id: int = 0) -> str:
    """A deleted document of `loom.documents` in the org `acme`."""
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, "
        "superseded_at, label_set_id) VALUES "
        f"('acme', '{namespace}', '{uri}', 'text', 1, '{deleted:%Y-%m-%d %H:%M:%S}', "
        f"{label_set_id})"
    )


@_SQL
@pytest.mark.parametrize("served", [True, False], ids=["shadow served", "shadow not served"])
async def test_each_page_row_reads_its_addresss_newest_tombstone_from_any_page(
    monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when the newest tombstone of a page row's address is read after the cursor's
    bound, so the namespace's row on a later page loses the shadow's later tombstone at its
    address, or over a row the caller is not served, whose tombstone would then bound the
    namespace's row's events. Pages of one row through the page read, each with the
    address read of its row."""

    async def load(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets, shadows={"eng~derived": (21,)} if served else {}
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    later = AT + timedelta(minutes=10)
    local = LocalCH(
        ddl("documents"),
        _stored("eng", "a.md", AT),
        _stored("eng~derived", "a.md", later, label_set_id=21),
        _stored("eng", "b.md", AT + timedelta(minutes=5)),
    )
    since = AT - timedelta(days=1)
    seen: list[tuple[str, str, str, str]] = []
    before = None
    for _ in range(3):
        page = await documents.list_deleted(
            "acme", "eng", window_start=since, before=before, limit=1, ch=local
        )
        if not page:
            break
        (r,) = page
        last = await documents.addresses_deleted_at(
            "acme", "eng", [r["source_uri"]], window_start=since, ch=local
        )
        seen.append(
            (r["namespace"], r["source_uri"], str(r["deleted_at"]), str(last[r["source_uri"]]))
        )
        before = (datetime.fromisoformat(str(r["deleted_at"])), r["source_uri"], r["namespace"])
    at, five, ten = (f"{t:%Y-%m-%d %H:%M:%S}" for t in (AT, AT + timedelta(minutes=5), later))
    expected = [("eng", "b.md", five, five), ("eng", "a.md", at, at)]
    if served:
        expected = [("eng~derived", "a.md", ten, ten), ("eng", "b.md", five, five)]
        expected.append(("eng", "a.md", at, ten))
    assert seen == expected


def _store(monkeypatch: pytest.MonkeyPatch, path: Path, *rows: str, served: bool) -> None:
    """The page and address reads by the server's statements over `rows`, the whole of
    `loom.documents`, kept under `path`, under a label scope that serves the derived
    shadow's set 21 when `served`; the other reads stay the world's."""

    async def load(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets, shadows={"eng~derived": (21,)} if served else {}
        )

    path.mkdir()
    local = KeptCH(path, ddl("documents"), *rows)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(documents, "list_deleted", _READ_PAGE)
    monkeypatch.setattr(documents, "addresses_deleted_at", _READ_ADDRESSES)
    monkeypatch.setattr(documents, "_default_client", lambda: local)


async def _walk(
    world: _World, cursor: str | None = None
) -> tuple[list[tuple[str, str]], list[str]]:
    """Every row of the deleted list in pages of one, from `cursor`, and each page's cursor."""
    seen: list[tuple[str, str]] = []
    cursors: list[str] = []
    for _ in range(5):
        page = await world.page(limit=1, cursor=cursor)
        seen += [(r["namespace"], r["source_uri"]) for r in page.rows]
        if page.next_cursor is None:
            return seen, cursors
        cursor = page.next_cursor
        cursors.append(cursor)
    raise AssertionError("the list did not end")


# One `knowledge.delete` of a.md tombstones the namespace's row and the derived shadow's
# in the same second; b.md was deleted a minute before.
_ONE_DELETE = (
    _stored("eng", "a.md", AT),
    _stored("eng~derived", "a.md", AT, label_set_id=21),
    _stored("eng", "b.md", AT - timedelta(minutes=1)),
)


@_SQL
@pytest.mark.parametrize("served", [True, False], ids=["shadow served", "shadow not served"])
async def test_a_page_that_ends_between_the_two_rows_of_one_delete_leaves_the_second_to_the_next(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: bool
) -> None:
    """Fails when the page is ordered and bounded by deletion time and address alone: the
    namespace's row and the derived shadow's at one address share both, so a page that
    ends on one of them skips the other. A caller not served the shadow reads the same
    pages, and cursors that hold the same positions, as from a store with no shadow row."""
    _store(monkeypatch, tmp_path / "pair", *_ONE_DELETE, served=served)
    seen, cursors = await _walk(world)
    if served:
        assert seen == [("eng~derived", "a.md"), ("eng", "a.md"), ("eng", "b.md")]
        return
    assert seen == [("eng", "a.md"), ("eng", "b.md")]
    _store(monkeypatch, tmp_path / "no-shadow", _ONE_DELETE[0], _ONE_DELETE[2], served=False)
    alone, alone_cursors = await _walk(world)
    assert alone == seen
    assert [_opened(c) for c in alone_cursors] == [_opened(c) for c in cursors]


@_SQL
async def test_a_cursor_of_time_and_address_alone_reads_on_past_both_rows_there(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A readable cursor that holds the deletion time and address alone, the form the other
    build of a rolling upgrade writes, reads on past both rows at that time and address, as
    that build does."""
    _store(monkeypatch, tmp_path / "pair", *_ONE_DELETE, served=True)
    position = [AT.replace(tzinfo=UTC).isoformat(), "a.md"]
    cursor = encode_bound_key(_SCOPE, json.dumps(position, separators=(",", ":")))
    assert await _walk(world, cursor) == ([("eng", "b.md")], [])
