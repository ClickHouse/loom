"""Under the Postgres authority a search reads its namespaces' gap, every revision
ClickHouse may not hold yet and, on self-managed replicas, every one whose clear left an
unconfirmed marker, before any leg (`pg_memory.gap`), and scores the search documents the
lanes will send or sent for them beside the fact leg instead of waiting for them
(`server.memory.app.search.overlay`). A namespace whose rows the caller's label scope may
leave out has no gap read: the search waits there for the revisions the caller reads."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.embedding
from server.auth import namespace_labels
from server.auth.jwt import AuthInfo
from server.core import diagnostics, label_scope, pg, request_work, unconfirmed
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import provenance
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.retrieval import vector_search
from server.memory.app.search import overlay, pg_validation
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.domain.search_types import SearchQuery
from server.memory.store import pg_memory
from server.memory.store.rows import MemoryRow, build_memory_version_row
from server.observability import degradations, pg_pipeline
from server.operations.base import Role
from server.settings import settings
from tests.unit._pg_selected import selected
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, FieldBoundCH
from tests.unit.clock_fake import ManualClock
from tests.unit.memory_rows import CONTENT_KEY, sealed
from tests.unit.test_gap_leg import _document, _Legs, _query, _vector

_NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
SET = pg_memory.MEMORY_ROW | pg_memory.SEARCH_DOC | pg_memory.AUDIT_ROW
# A copy (a pin, a touch, a status), and a memory.delete of an embedded type, which owes
# no retirement of the vectors below it.
COPY = DELETE = pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW
# A tombstone that owes the retirement of the vectors below it.
RETIRING_TOMBSTONE = pg_memory.MEMORY_ROW | pg_memory.OLD_VECTORS | pg_memory.AUDIT_ROW
KEY = ("a", "u", "-", "k")


@pytest.fixture(autouse=True)
def _embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.embedding, "get_embedder", lambda: SimpleNamespace(model_name="m"))


def _row(key: str, version: int, **over: Any) -> dict[str, Any]:
    head = MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        session_id="-",
        memory_key=key,
        memory_type="semantic",
        value=f"the deploy window for {key} is friday",
        confidence=1.0,
        version=version,
        pinned=False,
        created_at=_NOW - timedelta(days=1),
        expires_at=None,
        content_sha256="a" * 64,
    )
    return build_memory_version_row(head, **over)


def _staged(seed: int, model: str = "m") -> pg_memory.Staged:
    return pg_memory.Staged(model, _vector(seed), _vector(seed + 1))


_HEAD = object()  # the gap row's own revision is its key's head


def _gap_row(
    seq: int,
    targets: int,
    row: dict[str, Any],
    staged: Any = None,
    *,
    parked: bool = False,
    head: Any = _HEAD,
    marked: int = 0,
) -> Any:
    head = row if head is _HEAD else head
    return pg_memory.GapRow(seq, targets, parked, row, staged, head, marked)


def test_an_owed_document_with_staged_vectors_is_overlaid_at_its_version() -> None:
    overlaid = overlay.overlay_of([_gap_row(1, SET, _row("k", 10), _staged(5))])
    (document,) = overlaid.documents
    assert document["memory_key"] == "k" and document["version"] == 10
    assert document["embedding"] == _vector(5) and document["embedding_model"] == "m"
    assert overlaid.replaced == {KEY: 10}


@pytest.mark.parametrize(
    "staged", [None, _staged(5, model="another"), pg_memory.Staged("m", [], [])]
)
def test_a_document_the_lane_sends_as_a_stub_only_replaces_below_it(staged: Any) -> None:
    """Its writer staged no vectors, or under another model: the lane sends a stub, which
    ranks nowhere until the embedding worker fills it, and replaces the key's older
    documents. A document ClickHouse holds at the revision's own version stays: a writer
    with follow-ups (a restore, a merge, a summary's copy) inserts it itself, and the lane
    then settles the revision without sending one."""
    overlaid = overlay.overlay_of([_gap_row(1, SET, _row("k", 10), staged)])
    assert overlaid.documents == ()
    assert overlaid.replaced == {KEY: 9}


def test_a_copy_is_served_by_the_document_of_the_revision_it_copies() -> None:
    """A pin after a set: the set's document carries the pin's row, as the lane builds
    it; a copy whose revision is published changes no document."""
    pinned = _row("k", 11, pinned=1)
    overlaid = overlay.overlay_of(
        [
            _gap_row(1, SET, _row("k", 10), _staged(5), head=pinned),
            _gap_row(2, COPY, pinned),
        ]
    )
    (document,) = overlaid.documents
    assert document["version"] == 11
    assert overlaid.replaced == {KEY: 11}
    assert overlay.overlay_of([_gap_row(3, COPY, _row("j", 12))]).replaced == {}


def test_a_document_carries_its_keys_head_when_that_copy_is_already_published() -> None:
    """A status change ClickHouse already holds, over a set still owed: the document is
    built from the head, as the lane builds it, not from the set's older row, so the
    status and tag filters judge what the lane will send."""
    head = _row("k", 11, status="superseded", tags=[])
    overlaid = overlay.overlay_of(
        [_gap_row(1, SET, _row("k", 10, tags=["deploy"]), _staged(5), head=head)]
    )
    (document,) = overlaid.documents
    assert (document["version"], document["status"], document["tags"]) == (11, "superseded", [])


@pytest.mark.parametrize(
    "head",
    [
        None,  # erased
        _row("k", 11, tombstoned_at=_NOW),  # deleted since
        {**_row("k", 11), "content_sha256": "b" * 64},  # rewritten since
        _row("k", 10, redacted_at=_NOW),  # redacted
    ],
)
def test_a_revision_whose_head_serves_no_document_adds_none(head: Any) -> None:
    """The lane settles such a revision unsent, so the overlay adds nothing for it and
    leaves ClickHouse's rows from its version up to validation."""
    overlaid = overlay.overlay_of([_gap_row(1, SET, _row("k", 10), _staged(5), head=head)])
    assert overlaid.documents == () and overlaid.replaced == {KEY: 9}


def test_a_delete_adds_no_document_and_validation_drops_the_older_one() -> None:
    """A memory.delete of an embedded type owes no document change: the set before it
    adds none, as its head is deleted, and the stored document of the key is left to
    validation, which drops it."""
    deleted = _row("k", 11, tombstoned_at=_NOW)
    overlaid = overlay.overlay_of(
        [
            _gap_row(1, SET, _row("k", 10), _staged(5), head=deleted),
            _gap_row(2, DELETE, deleted),
        ]
    )
    assert overlaid.documents == () and overlaid.replaced == {KEY: 9}


def test_a_retiring_tombstone_replaces_the_documents_below_it() -> None:
    deleted = _row("k", 11, tombstoned_at=_NOW)
    overlaid = overlay.overlay_of([_gap_row(1, RETIRING_TOMBSTONE, deleted)])
    assert overlaid.documents == () and overlaid.replaced == {KEY: 10}


class _PG:
    """Answers the gap's statements from `records`, a probe with `value`, and records each
    statement."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records
        self.value: Any = False
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "memory_journal" not in sql:
            return self.records
        # The journal's statement: a row for each revision asked for.
        asked = set(zip(args[1], args[2], strict=True))
        rows: dict[tuple[str, int], dict[str, Any]] = {}
        for r in self.records:
            if (r["namespace"], r["seq"]) in asked:
                rows.setdefault((r["namespace"], r["seq"]), r)
        return list(rows.values())

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return self.value


def _record(
    namespace: str,
    seq: int | None,
    row: dict[str, Any] | None,
    *,
    key: bytes = CONTENT_KEY,
    **over: Any,
) -> Any:
    """One row of the gap statement as Postgres returns it, its row sealed under `key`; its
    namespace holds an owed delivery unless `owing` says otherwise."""
    staged = _staged(5)
    record = {
        "namespace": namespace,
        "generation": 7,
        "seq": seq,
        "committed_at": _NOW if seq is not None else None,
        "targets": SET if seq is not None else None,
        "parked": False if seq is not None else None,
        "owing": True if seq is not None else None,
        "row": None if row is None else _head(row, key),
        "content_key": key,
        "head_seq": seq,
        "head": None,
        "head_content_key": CONTENT_KEY,
        "staged_agent": "a",
        "staged_user_id": "u",
        "staged_session_id": "-",
        "embedding_model": "m",
        "embedding": pg_memory.bfloat16_bytes(staged.embedding),
        "key_embedding": pg_memory.bfloat16_bytes(staged.key_embedding),
        "conflict_checked_at": None,
        "marker": None,
        "doc_marker": None,
    }
    return {**record, **over}


def _marker(
    namespace: str, marker: int, seq: int | None, target: int, row: Any = None, **over: Any
) -> Any:
    """A marker as the gap statement returns it, `target` the one it marks, with the journal
    row of its revision for the second statement, which finds a search document's marker
    again; a direct write's names no revision."""
    document = seq is not None and target & pg_memory.SEARCH_DOC
    return _record(
        namespace,
        seq,
        row,
        marker=marker,
        doc_marker=marker if document else None,
        generation=None,
        targets=target,
        parked=False,
        owing=None,
        **over,
    )


_SELF_MANAGED = unconfirmed.Listing("c", False, {})


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> _PG:
    store = _PG([])
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", store.fetch)
    monkeypatch.setattr(pg, "fetchval", store.fetchval)
    monkeypatch.setattr(settings, "pg_search_overlay_rows", 2)

    async def _no_wait(*_: Any, **__: Any) -> None:
        raise AssertionError("a search within the cap waits for no delivery")

    monkeypatch.setattr(pg_validation, "wait_searchable", _no_wait)
    return store


async def test_the_deliveries_and_the_markers_are_read_in_one_statement(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owed and the parked deliveries, each through its own index, and the newest
    unconfirmed marker of each namespace, from one snapshot: a marker read on its own could
    miss a delivery cleared, and marked, between the two. A namespace with nothing owed
    still answers. The journal rows of the gap come from a second statement, by the commit
    times the first read. On SharedMergeTree a marker makes the pass read sequentially, and
    only the newest of each namespace is read."""
    monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", True, {}))
    postgres.records = [
        _record("n", 3, _row("k", 10)),
        _record("m", None, None),
        _marker("n", 7, 2, pg_memory.SEARCH_DOC),
    ]
    overlays, sequential = await overlay.admit("o", ["n", "m"], None)
    (sql, args), (journal, sent) = postgres.calls
    assert pg_memory._OWED_DELIVERY in sql and pg_memory._PARKED_DELIVERY in sql
    assert unconfirmed.TABLE in sql and "u.namespace = n.namespace" in sql
    assert "memory_journal" not in sql and "memory_vector_stage" not in sql
    assert args == ("o", ["n", "m"], pg_memory.SEARCHED, 3, 1)
    assert "j.committed_at = ANY($4::timestamptz[])" in journal
    assert pg_memory._DOC_MARKER in journal
    assert sent == ("o", ["n"], [3], [_NOW])
    assert sequential is True and list(overlays) == ["n"]
    (document,) = overlays["n"].documents
    assert document["embedding"] == pg_memory.bfloat16_floats(pg_memory.bfloat16_bytes(_vector(5)))


@pytest.mark.parametrize(
    ("clear", "documents", "confirmed"),
    [
        ("marked", [10], []),
        ("confirmed", [], []),
        ("marked, stage gone", [], [("o", ["n"], 9, {})]),
    ],
)
async def test_a_delivery_cleared_between_the_statements(
    postgres: _PG,
    monkeypatch: pytest.MonkeyPatch,
    clear: str,
    documents: list[int],
    confirmed: list[Any],
) -> None:
    """On self-managed replicas, a delivery the first statement read as owed and cleared
    before the second: a clear that left a marker kept the staged vectors, which the overlay
    scores; a confirmed one took them, and every replica shows the row ClickHouse serves. A
    clear that left a marker and took them too (a build that keeps no stage for a marker,
    or a lost stage) has its namespace confirmed up to the marker the second statement
    found. A marker found there makes the read sequential."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    seen: list[tuple[Any, ...]] = []

    async def _confirm(
        org: str, namespaces: Any, marked: int, behind: Any, *_: Any, **__: Any
    ) -> None:
        seen.append((org, list(namespaces), marked, dict(behind)))

    monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
    first = _record("n", 3, _row("k", 10))
    postgres.records = [first]
    fetch = postgres.fetch

    async def _cleared_between(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "memory_journal" in sql:
            cleared: dict[str, Any] = {"committed_at": None}
            if clear != "confirmed":
                cleared["doc_marker"] = 9
            if clear != "marked":
                cleared |= {"embedding": None, "key_embedding": None}
            postgres.records = [{**first, **cleared}]
        return await fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", _cleared_between)
    overlays, sequential = await overlay.admit("o", ["n"], None)
    assert sequential is (clear != "confirmed")
    assert [d["version"] for d in overlays["n"].documents] == documents
    assert seen == confirmed
    assert pg_memory._DOC_MARKER in postgres.calls[-1][0]


async def _no_confirm(*_: Any, **__: Any) -> None:
    raise AssertionError("every marker of the namespace is overlaid: nothing is confirmed")


async def test_on_self_managed_replicas_a_marked_revision_is_scored_from_its_kept_stage(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write whose clear left its markers, its memory row's and its search document's:
    its revision is read through the markers, with the commit time that names its journal
    partition, and its document is scored from the vectors its marker kept. Nothing is
    confirmed; the pass reads sequentially, as a marker makes it."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    monkeypatch.setattr(pg_validation, "wait_confirmed", _no_confirm)
    postgres.records = [
        _record("n", None, None),
        _marker("n", 8, 3, pg_memory.SEARCH_DOC, _row("k", 10)),
        _marker("n", 7, 3, pg_memory.MEMORY_ROW, _row("k", 10)),
    ]
    overlays, sequential = await overlay.admit("o", ["n"], None)
    (sql, args), (journal, sent) = postgres.calls
    assert "m.committed_at" in sql
    assert args == ("o", ["n"], pg_memory.SEARCHED, 3, 5)
    assert sent == ("o", ["n"], [3], [_NOW])
    assert sequential is True
    (document,) = overlays["n"].documents
    assert (document["memory_key"], document["version"]) == ("k", 10)
    assert overlays["n"].replaced == {KEY: 10}


async def test_a_marked_target_and_an_owed_one_of_a_revision_are_one_gap_row(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delivery still owing its memory row whose search document's clear was marked:
    one revision, owing both, read from the journal once."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    monkeypatch.setattr(pg_validation, "wait_confirmed", _no_confirm)
    postgres.records = [
        _record("n", 3, _row("k", 10), targets=pg_memory.MEMORY_ROW),
        _marker("n", 7, 3, pg_memory.SEARCH_DOC),
    ]
    gap = await pg_memory.gap("o", ["n"], 2, _SELF_MANAGED)
    ((sent, args),) = [c for c in postgres.calls if "memory_journal" in c[0]]
    assert args[1:3] == (["n"], [3])
    (row,) = gap.rows["n"]
    assert (row.targets, row.marked) == (pg_memory.SEARCHED, pg_memory.SEARCH_DOC)
    assert gap.markers == {"n": 7} and gap.unread == frozenset()


@pytest.mark.parametrize(
    ("case", "confirmed"),
    [("stage lost", True), ("head deleted", False), ("journal row gone", True)],
)
async def test_a_marked_revision_the_overlay_cannot_score_is_confirmed(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch, case: str, confirmed: bool
) -> None:
    """Its stage was lost, or its journal row is past the horizon: ClickHouse's document
    of it may be on one replica only, and the overlay has none to score in its place, so
    its namespace's markers are confirmed, as at the barrier. One whose key's head serves
    no document needs none."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    seen: list[tuple[Any, ...]] = []

    async def _confirm(
        org: str, namespaces: Any, marked: int, behind: Any, *_: Any, **__: Any
    ) -> None:
        seen.append((org, list(namespaces), marked, dict(behind)))

    monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
    row: Any = _row("k", 10)
    over: dict[str, Any] = {"embedding": None, "key_embedding": None}
    if case == "head deleted":
        over |= {"head_seq": 4, "head": _head(_row("k", 11, tombstoned_at=_NOW))}
    elif case == "journal row gone":
        row, over = None, {}
    postgres.records = [
        _record("n", None, None),
        _marker("n", 7, 3, pg_memory.SEARCH_DOC, row, **over),
    ]
    _, sequential = await overlay.admit("o", ["n"], None)
    assert seen == ([("o", ["n"], 7, {})] if confirmed else []) and sequential is True


async def test_a_direct_writes_marker_is_confirmed_beside_the_overlay(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A direct write's marker names no revision the overlay could score: its namespace's
    markers are confirmed, as at the barrier, while its owed revisions are overlaid and
    nothing owed is waited for. Another namespace's markers are not."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    confirmed: list[tuple[Any, ...]] = []

    async def _confirm(
        org: str, namespaces: Any, marked: int, behind: Any, *_: Any, **__: Any
    ) -> None:
        confirmed.append((org, list(namespaces), marked, dict(behind)))

    monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
    postgres.records = [
        _record("n", 3, _row("k", 10)),
        _record("m", None, None),
        _marker("n", 7, None, pg_memory.MEMORY_ROW),
        _marker("m", 9, 5, pg_memory.SEARCH_DOC, _row("j", 4)),
    ]
    overlays, sequential = await overlay.admit("o", ["n", "m"], None)
    assert confirmed == [("o", ["n"], 7, {})]
    assert sequential is True and sorted(overlays) == ["m", "n"]


@pytest.mark.parametrize("markers", [3, 5])
async def test_markers_past_the_cap_are_confirmed_not_overlaid(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch, markers: int
) -> None:
    """More marked revisions than LOOM_PG_SEARCH_OVERLAY_ROWS, or more markers than the
    read takes (twice the cap and one): the namespace is not overlaid, and its markers are
    confirmed; it holds no owed delivery, so nothing is waited for."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    confirmed: list[tuple[Any, ...]] = []

    async def _confirm(
        org: str, namespaces: Any, marked: int, behind: Any, *_: Any, **__: Any
    ) -> None:
        confirmed.append((org, list(namespaces), marked, dict(behind)))

    monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
    seqs = [1, 2, 3] if markers == 3 else [1, 1, 2, 2, 3]
    postgres.records = [
        _record("n", None, None),
        *(
            _marker("n", 10 + i, seq, pg_memory.SEARCH_DOC, _row(f"k{seq}", seq))
            for i, seq in enumerate(seqs)
        ),
    ]
    overlays, sequential = await overlay.admit("o", ["n"], None)
    assert confirmed == [("o", ["n"], 9 + markers, {})]
    assert overlays == {} and sequential is True
    assert not any("memory_journal" in sql for sql, _ in postgres.calls)


@pytest.mark.parametrize("parked", [False, True])
async def test_markers_past_the_cap_beside_deliveries_leave_the_deliveries_overlaid(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch, parked: bool
) -> None:
    """Two marked revisions beside one delivery, owed or parked, pass
    LOOM_PG_SEARCH_OVERLAY_ROWS together but not alone: the delivery is overlaid, nothing is
    waited for or named parked, and only the markers are confirmed."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    confirmed: list[tuple[Any, ...]] = []

    async def _confirm(
        org: str, namespaces: Any, marked: int, behind: Any, *_: Any, **__: Any
    ) -> None:
        confirmed.append((org, list(namespaces), marked, dict(behind)))

    monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
    postgres.records = [
        _record("n", 3, _row("k", 10), parked=parked, owing=not parked),
        _marker("n", 11, 1, pg_memory.SEARCH_DOC, _row("k1", 1)),
        _marker("n", 12, 2, pg_memory.SEARCH_DOC, _row("k2", 2)),
    ]
    degradations.begin()
    overlays, sequential = await overlay.admit("o", ["n"], None)
    assert confirmed == [("o", ["n"], 12, {})] and sequential is True
    assert [d["version"] for d in overlays["n"].documents] == [10]
    ((_, args),) = [c for c in postgres.calls if "memory_journal" in c[0]]
    assert args[1:3] == (["n"], [3])
    assert degradations.current() == []


async def test_a_delivery_carried_forward_between_the_statements_is_read_at_its_copy(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal's drop copied its row to the current hour and dropped the partition the
    first statement saw it in: the journal is read once more at the copy, and the gap keeps
    seq order."""
    copied = _NOW + timedelta(hours=49)
    postgres.records = [_record("n", 3, _row("k3", 10)), _record("n", 4, _row("k4", 11))]
    answers = [
        [
            {**postgres.records[0], "row": None, "committed_at": copied},
            postgres.records[1],
        ],
        [{**postgres.records[0], "committed_at": copied}],
    ]
    fetch = postgres.fetch

    async def _carried(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "memory_journal" not in sql:
            return await fetch(sql, *args)
        postgres.calls.append((sql, args))
        return answers.pop(0)

    monkeypatch.setattr(pg, "fetch", _carried)
    gap = await pg_memory.gap("o", ["n"], 2)
    assert [g.seq for g in gap.rows["n"]] == [3, 4]
    _, (_, first), (_, again) = postgres.calls
    assert first[1:] == (["n", "n"], [3, 4], [_NOW, _NOW]) and again[1:] == (["n"], [3], [copied])


async def test_a_search_of_a_namespace_with_no_gap_reads_no_journal(postgres: _PG) -> None:
    """One statement, on the deliveries alone: a statement on the journal plans every
    partition of it, so only a gap within the cap sends one."""
    postgres.records = [_record("m", None, None)]
    assert await overlay.admit("o", ["m"], None) == ({}, False)
    ((sql, _),) = postgres.calls
    assert "memory_journal" not in sql


async def test_on_one_server_the_gap_reads_no_marker(postgres: _PG) -> None:
    """An insert is visible at its acknowledgement, so nothing is marked and the pass
    reads plain."""
    postgres.records = [_record("n", 3, _row("k", 10))]
    overlays, sequential = await overlay.admit("o", ["n"], None)
    (sql, args), (journal, _) = postgres.calls
    assert unconfirmed.TABLE not in sql + journal and len(args) == 4
    assert sequential is False and list(overlays) == ["n"]


async def test_an_erased_revision_is_not_overlaid(postgres: _PG) -> None:
    """An erasure deletes the revision and its staged vectors: the delivery it has not yet
    deleted sends nothing, and the search scores nothing for it."""
    postgres.records = [_record("n", 3, None, embedding=None, key_embedding=None)]
    assert await overlay.admit("o", ["n"], None) == ({}, False)


async def test_a_namespace_past_the_cap_is_waited_for_instead(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One holding an owed delivery, among parked ones too: through the generation the gap
    read saw, as the barrier waits, then probed for a write parked meanwhile; the
    namespaces within the cap are overlaid."""
    waited: list[tuple[str, int]] = []

    async def _wait(org: str, namespace: str, through: int, **_: Any) -> None:
        waited.append((namespace, through))

    monkeypatch.setattr(pg_validation, "wait_searchable", _wait)
    postgres.records = [
        _record("m", 1, _row("k1", 1), generation=5, parked=True),
        *(_record("m", seq, _row(f"k{seq}", seq), generation=5) for seq in (2, 3)),
        _record("n", 4, _row("k", 10)),
    ]
    overlays, sequential = await overlay.admit("o", ["n", "m"], 0.5)
    assert waited == [("m", 5)] and sequential is True and list(overlays) == ["n"]
    _, (journal, sent), (probe, args) = postgres.calls
    assert "memory_journal" in journal and sent[1:3] == (["n"], [4])
    assert probe.startswith("SELECT EXISTS") and args == ("o", pg_memory.SEARCHED, ["m"])


@pytest.mark.parametrize("head", [False, True])
async def test_a_namespace_past_the_cap_with_only_parked_deliveries_is_not_waited_for(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch, head: bool
) -> None:
    """Nothing there is owed, so nothing is waited for or recorded and the pass reads plain,
    on self-managed replicas too: the namespace is only probed for a parked live head, which
    the answer names."""
    monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", False, {}))
    waits: list[str] = []
    monkeypatch.setattr(pg_pipeline, "record_search_wait", lambda outcome, _: waits.append(outcome))
    postgres.records = [
        _record("m", seq, _row(f"k{seq}", seq), parked=True, owing=False) for seq in (1, 2, 3)
    ]
    postgres.value = head
    degradations.begin()
    assert await overlay.admit("o", ["m"], None) == ({}, False)
    assert waits == []
    _, (probe, args) = postgres.calls
    assert probe.startswith("SELECT EXISTS") and args == ("o", pg_memory.SEARCHED, ["m"])
    assert degradations.current() == (["memory.search: writes_parked"] if head else [])


def _head(row: dict[str, Any], key: bytes = CONTENT_KEY) -> dict[str, Any]:
    """A journal row or a head as the gap statement returns it: its typed columns and its
    row, sealed under `key`."""
    stored = sealed(pg_memory.encode_row(row), key)
    return {**{col: row[col] for col in TYPED_HEAD_FIELDS}, "row": stored}


async def test_the_gap_reads_each_keys_head_when_it_is_a_newer_revision(postgres: _PG) -> None:
    tagged = _row("k", 11, tags=["ops"])
    postgres.records = [_record("n", 3, _row("k", 10), head_seq=4, head=_head(tagged))]
    overlays, _ = await overlay.admit("o", ["n"], None)
    (document,) = overlays["n"].documents
    assert (document["version"], document["tags"]) == (11, ["ops"])


async def test_a_newer_head_under_another_memory_id_opens_with_its_own_key(postgres: _PG) -> None:
    """A delete and a bulk set since give the key a new memory id, so a new content key:
    the newer head is opened with its own key, not the revision's."""
    old_key, new_key = os.urandom(32), os.urandom(32)
    tagged = {**_row("k", 11, tags=["ops"]), "memory_id": "22222222-2222-2222-2222-222222222222"}
    postgres.records = [
        _record(
            "n",
            3,
            _row("k", 10),
            key=old_key,
            head_seq=4,
            head=_head(tagged, new_key),
            head_content_key=new_key,
        )
    ]
    overlays, _ = await overlay.admit("o", ["n"], None)
    (document,) = overlays["n"].documents
    assert (document["version"], document["tags"]) == (11, ["ops"])


async def test_a_parked_revision_is_overlaid_and_not_named(postgres: _PG) -> None:
    """The gap holds parked deliveries too: the search serves what they owe, so its answer
    names no parked write."""
    postgres.records = [_record("n", 3, _row("k", 10), parked=True)]
    degradations.begin()
    overlays, _ = await overlay.admit("o", ["n"], None)
    assert overlays["n"].documents and degradations.current() == []


@pytest.mark.parametrize(
    ("over", "named"),
    [
        ({"embedding": None, "key_embedding": None}, True),  # no staged vectors
        ({"embedding_model": "another"}, True),
        ({"head_seq": 4, "head": _head(_row("k", 11, tombstoned_at=_NOW))}, False),
    ],
)
async def test_a_parked_head_the_overlay_cannot_serve_is_named(
    postgres: _PG, over: dict[str, Any], named: bool
) -> None:
    """A parked revision that is still its key's live head and gets no document from the
    overlay: ClickHouse holds an older version of the key or none, so the answer names
    `memory.search: writes_parked`, as the barrier does. One no longer the live head (a
    delete since) is not named."""
    postgres.records = [_record("n", 3, _row("k", 10), parked=True, **over)]
    degradations.begin()
    await overlay.admit("o", ["n"], None)
    assert degradations.current() == (["memory.search: writes_parked"] if named else [])


# A removal entry that lapsed in "n" and that the caller does not hold: a row of "n" that
# carries it is one the caller does not read, so its scope may leave rows of "n" out
# (`LabelScope.leaves_out`).
_ENTRY = "src#1:everyone"
_HIDES = label_scope.LabelScope(targets=("n",), unheld={"n": (_ENTRY,)})


# The table whose rows the readable wait judges.
_MEMORY = "loom.memory"
_MEMORY_ID = "11111111-1111-1111-1111-111111111111"


def _hidden(key: str, version: int, **over: Any) -> dict[str, Any]:
    """A row of "n" that carries the lapsed removal the caller does not hold."""
    return _row(key, version, reach_removed=[_ENTRY], **over)


def _memos() -> tuple[object, ...]:
    """The memos a read here reads and fills: the request's (`request_work.memo`) and those
    a principal binds for it, its label scopes, their gate checks and their item loads."""
    return (
        request_work._memos_apart.get(),
        namespace_labels.scope_memo.get(),
        namespace_labels.reach_memo.get(),
        namespace_labels.items_memo.get(),
    )


# A reader of "n", bound as the op endpoint binds a caller.
_READER = AuthInfo(
    subject="ana", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=False
)


def _bind_memos() -> None:
    """Bind the memos `set_current_auth` binds for a principal, empty."""
    namespace_labels.scope_memo.set((object(), {}))
    namespace_labels.reach_memo.set(namespace_labels.GateChecks())
    namespace_labels.items_memo.set((object(), namespace_labels.ItemMemo()))


class _Search:
    """A search by a caller whose label scope is `scope`, over the revisions Postgres holds
    of its namespaces: the gap statement reads them (`pg_memory.gap`, its journal statement
    included), and the wait over the revisions a caller reads judges them by their rows
    (`label_scope.admits`). Records what the search waits for, the markers it asks a
    replica to show, the parked writes it names and the statements it sends outside that
    judged wait, which runs as private work, as validation's private head reads are
    (`private`)."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope = _HIDES
    ) -> None:
        self.store = _PG([])
        # (namespace, seq, row, parked, marker): the row None when not found.
        self.revisions: list[tuple[str, int, dict[str, Any] | None, bool, int]] = []
        self.waited: list[tuple[str, int, list[int] | None, float | None]] = []
        self.confirmed: list[tuple[Any, ...]] = []
        self.noted: list[str] = []
        # memory_key -> (version, hidden) of the head Postgres holds of each key of "n".
        self.heads: dict[str, tuple[int, bool]] = {}
        # memory_key -> (version, by a move) of a deleted head of a key of "n" the scope
        # admits, and (version, live) of a key's head under "n~derived" the scope leaves out.
        self.deleted: dict[str, tuple[int, bool]] = {}
        self.shadow: dict[str, tuple[int, bool]] = {}
        # (namespace, seq, writer, parked) of each revision a writer committed that is still
        # owed, or whose delivery parked while its row is the key's live head.
        self.written: list[tuple[str, int, str, bool]] = []
        # For each private head read: whether it read none of the memos the last head read
        # outside private work read, nor those an earlier private head read read (`_memos`).
        self.private: list[bool] = []
        self.public_memos: tuple[object, ...] = ()
        self.private_memos: list[tuple[object, ...]] = []
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(settings, "pg_search_overlay_rows", 2)
        monkeypatch.setattr(pg, "fetch", self._fetch)
        monkeypatch.setattr(pg, "fetchval", self.store.fetchval)
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        monkeypatch.setattr(pg_validation, "wait_searchable", self._wait)
        monkeypatch.setattr(pg_validation, "wait_confirmed", self._confirm)
        monkeypatch.setattr(pg_validation, "wait_kept", self._kept)
        monkeypatch.setattr(pg_validation, "note_parked", lambda: self.noted.append("parked"))
        monkeypatch.setattr(pg_memory, "unpublished_any", self._any)
        monkeypatch.setattr(pg_memory, "unpublished", self._unpublished)
        monkeypatch.setattr(pg_memory, "own_unpublished", self._own)
        monkeypatch.setattr(pg_memory, "parked_among", AsyncMock(return_value=False))

    def owe(
        self,
        seq: int,
        row: dict[str, Any] | None,
        *,
        namespace: str = "n",
        parked: bool = False,
        **over: Any,
    ) -> None:
        self.revisions.append((namespace, seq, row, parked, 0))
        self.store.records.append(_record(namespace, seq, row, parked=parked, **over))

    def mark(self, marker: int, seq: int, row: dict[str, Any] | None, **over: Any) -> None:
        """A revision of "n" published, whose search document's marker a self-managed
        replica may not show yet."""
        self.revisions.append(("n", seq, row, False, marker))
        self.store.records.append(_marker("n", marker, seq, pg_memory.SEARCH_DOC, row, **over))

    async def outcome(
        self, namespaces: tuple[str, ...] = ("n",), cap_s: float | None = None
    ) -> tuple[Any, ...]:
        for namespace in namespaces:
            owing = any(
                n == namespace and not parked and not marker
                for n, _, _, parked, marker in self.revisions
            )
            deliveries = [
                r
                for r in self.store.records
                if r["namespace"] == namespace and r["seq"] is not None and r["marker"] is None
            ]
            for r in deliveries:
                r["owing"] = owing
            if not deliveries:
                self.store.records.insert(0, _record(namespace, None, None))
        overlays, sequential = await overlay.admit("o", list(namespaces), cap_s)
        documents = {ns: [d["memory_key"] for d in o.documents] for ns, o in overlays.items()}
        statements = len(self.store.calls)
        waited = [w[:3] for w in self.waited]
        return documents, sequential, waited, self.confirmed, self.noted, statements

    async def _fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        """The store's answer, the gap statement's of the namespaces it names alone, and
        validation's read of the heads (`pg_memory.live_versions`) from `heads`."""
        if "memory_key, memory_type, version, content_sha256" in sql:
            return self._heads(sql, args)
        rows = await self.store.fetch(sql, *args)
        return rows if "memory_journal" in sql else [r for r in rows if r["namespace"] in args[1]]

    def _heads(self, sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
        """Each document's head, every one in `heads` live and of the document's type: a
        hidden one only where the statement reads whether the label scope admits it; a
        deleted one (`deleted`) only where a move deleted it, the statement reads the key's
        head under its other name and that one (`shadow`) is live or newer; a key with no
        entry has no head that shows its document. A row holds only the columns the statement selects
        (`selected`)."""
        if diagnostics.codes_only():
            mine = _memos()
            read = [self.public_memos, *self.private_memos]
            self.private.append(
                all(
                    own is not theirs
                    for memos in read
                    for own, theirs in zip(mine, memos, strict=True)
                )
            )
            self.private_memos.append(mine)
        else:
            self.public_memos = _memos()
            self.store.calls.append((sql, args))
        judged = "AS admitted" in sql
        other_name = "AS by_a_move" in sql and "AS moved" in sql
        names = "namespace agent user_id session_id memory_key memory_type version content_sha256"
        found = []
        for doc in zip(*args[1:9], strict=True):
            head = self.heads.get(doc[4])
            moved = False
            if head is None and doc[4] in self.deleted:
                (version, by_a_move), other = self.deleted[doc[4]], self.shadow.get(doc[4])
                moved = other_name and by_a_move and other is not None
                moved = moved and (other[1] or other[0] > version)
                head = (version, False) if moved else None
            if head is None or (head[1] and not judged) or not doc[6]:
                continue
            row = dict(zip(names.split(), doc, strict=True))
            row |= {"memory_id": _MEMORY_ID, "head_version": head[0], "head_sha": "a" * 64}
            found.append(row | {"admitted": not head[1], "moved": moved})
        # Only the columns the statement selects, as asyncpg returns them.
        return selected(sql, found)

    async def _wait(
        self,
        org: str,
        namespace: str,
        through: int,
        *,
        deadline: float | None = None,
        owed: int = pg_memory.SEARCHED,
        seqs: Any = None,
    ) -> None:
        self.waited.append((namespace, through, None if seqs is None else list(seqs), deadline))

    async def _confirm(self, org: str, namespaces: Any, marked: int, *_: Any, **__: Any) -> None:
        self.confirmed.append(("confirm", list(namespaces), marked))

    async def _kept(self, org: str, kept: Any, *_: Any, **__: Any) -> None:
        self.confirmed.append(("kept", dict(kept.ids), dict(kept.seqs)))

    async def _any(
        self, org: str, namespaces: Any, owed: int, *, marked: bool, parked: bool
    ) -> bool:
        return any(
            n in namespaces and ((not p and not m) or (parked and p) or (marked and bool(m)))
            for n, _, _, p, m in self.revisions
        )

    async def _unpublished(
        self,
        org: str,
        namespaces: Any,
        owed: int,
        *,
        marked: bool,
        scope: label_scope.LabelScope,
        parked: Any = None,
    ) -> pg_memory.Pending:
        kept = [
            (n, s, row, p, m)
            for n, s, row, p, m in self.revisions
            if n in namespaces and (row is None or label_scope.admits(row, scope, table=_MEMORY))
        ]
        found = [
            pg_memory.Unpublished(n, s, m) for n, s, _, p, m in kept if not p and (marked or not m)
        ]
        # A live head is judged by its journal row, so one not found is not kept.
        held = parked is not None and any(p and row is not None for _, _, row, p, _ in kept)
        return pg_memory.Pending(found, held)

    async def _own(
        self,
        org: str,
        namespaces: Any,
        owed: int,
        *,
        actor: str,
        marked: bool,
        parked: Any = None,
    ) -> pg_memory.Pending:
        """The owed revisions `actor` committed in `namespaces`, and whether one of its
        parked live heads is there (`written`)."""
        own = [
            (n, seq, p) for n, seq, writer, p in self.written if n in namespaces and writer == actor
        ]
        found = [pg_memory.Unpublished(n, seq, 0) for n, seq, p in own if not p]
        return pg_memory.Pending(found, parked is not None and any(p for *_, p in own))


# What a world holds: a function that adds its revisions to a search.
Write = Callable[[_Search], None]


def _owed_within_the_cap(search: _Search) -> None:
    search.owe(1, _hidden("h1", 1))


def _owed_past_the_cap(search: _Search) -> None:
    for seq in (1, 2, 3):
        search.owe(seq, _hidden(f"h{seq}", seq))


def _parked_head_unserved(search: _Search) -> None:
    """A parked live head the overlay gets no document of: its writer staged no vectors."""
    search.owe(1, _hidden("h1", 1), parked=True, embedding=None, key_embedding=None)


def _parked_past_the_cap(search: _Search) -> None:
    for seq in (1, 2, 3):
        search.owe(seq, _hidden(f"h{seq}", seq), parked=True)
    search.store.value = True  # the probe finds a parked live head, whoever reads it


def _marked_stage_lost(search: _Search) -> None:
    """A published revision whose marker stands and whose staged vectors are gone, while
    its key's head serves a live embedded row from it."""
    search.mark(7, 1, _hidden("h1", 1), embedding=None, key_embedding=None)


_HIDDEN_WRITES = [
    pytest.param(_owed_within_the_cap, id="owed-within-the-cap"),
    pytest.param(_owed_past_the_cap, id="owed-past-the-cap"),
    pytest.param(_parked_head_unserved, id="parked-head-unserved"),
    pytest.param(_parked_past_the_cap, id="parked-past-the-cap"),
    pytest.param(_marked_stage_lost, id="marked-stage-lost"),
]


def _none(search: _Search) -> None:
    """The caller wrote nothing that is still owed."""


def _own_owed(search: _Search) -> None:
    """The caller's own write, still owed, beside what it does not read: in the world with
    those, the deliveries of "n" pass the cap of two together, and alone they do not."""
    search.owe(9, _row("mine", 9))


@pytest.mark.parametrize("readable", [_none, _own_owed])
@pytest.mark.parametrize("hidden", _HIDDEN_WRITES)
async def test_a_revision_the_caller_does_not_read_changes_neither_the_cap_nor_the_wait(
    monkeypatch: pytest.MonkeyPatch, hidden: Write, readable: Write
) -> None:
    """Two worlds on self-managed replicas, one holding a revision of "n" the caller's scope
    leaves out that ClickHouse lacks, whose delivery parked, or whose marker stands with its
    stage gone. Fails when the search overlays, waits, reads sequentially, asks a replica
    for a marker, names a parked write or sends a statement in one world and not the other:
    each tells the caller that a write it may not read is in flight. With the caller's own
    owed write beside it, the cap would be reached in one world alone."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    quiet = _Search(monkeypatch)
    readable(quiet)
    expected = await quiet.outcome()
    world = _Search(monkeypatch)
    readable(world)
    hidden(world)
    assert await world.outcome() == expected


async def test_a_revision_the_caller_reads_of_a_name_its_scope_narrows_holds_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which deliveries of "n" the caller reads is told by their journal rows, which the
    gap statement does not read: the name is not overlaid, and the search waits for the
    revisions the caller reads, then reads sequentially. Fails when the caller's own owed
    write is not waited for, or when the gap of "n" is read."""
    search = _Search(monkeypatch)
    _own_owed(search)
    assert await search.outcome() == ({}, True, [("n", 9, [9])], [], [], 0)


async def test_a_parked_head_the_caller_reads_of_a_name_its_scope_narrows_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a parked live head the caller reads is not named, where nothing waits
    for it and ClickHouse holds an older version of its key or none."""
    search = _Search(monkeypatch)
    search.owe(1, _row("mine", 1), parked=True)
    assert await search.outcome() == ({}, False, [], [], ["parked"], 0)


# A reader of "n" whole and of a label set of its derived shadow, where a labelled write of
# that set is stored.
_READS_SHADOW = label_scope.LabelScope(targets=("n",), shadows={"n~derived": (7,)})
_ME = "human:ana"


@pytest.mark.parametrize(
    ("scope", "waited"),
    [(_READS_SHADOW, [("n~derived", 9, [9])]), (label_scope.LabelScope(targets=("n",)), [])],
    ids=["reads_the_shadow", "reads_no_set_of_it"],
)
async def test_the_callers_own_labelled_write_in_a_shadow_it_reads_holds_the_search(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, waited: list[Any]
) -> None:
    """The caller reads "n" whole; its labelled write, stored in "n~derived", is still owed
    there beside another writer's. The gap statement reads "n" alone, so the search waits
    for the caller's own revision there by the writer its delivery names, then reads
    sequentially, as every other read made for a caller does, where the caller's scope reads
    a label set of the shadow. Fails when the caller's own labelled write is not waited
    for, so the search misses it until it is published, when the other writer's revision
    holds the search, or when a caller whose scope reads no set of the shadow waits
    there."""
    monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": _ME)
    search = _Search(monkeypatch, scope)
    search.written = [("n~derived", 9, _ME, False), ("n~derived", 10, "human:bo", False)]
    # One statement outside the wait: the gap statement of "n", which finds no gap.
    assert await search.outcome() == ({}, bool(waited), waited, [], [], 1)


async def test_a_parked_live_head_of_the_callers_in_a_shadow_it_reads_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's labelled write in "n~derived" is the key's live head there and its
    delivery parked. Fails when the caller's parked head is not named in `writes_parked`,
    where nothing waits for it and ClickHouse holds an older version of its key or none,
    when the search waits for it, or when another writer's parked head there is named."""
    monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": _ME)
    search = _Search(monkeypatch, _READS_SHADOW)
    search.written = [("n~derived", 9, _ME, True)]
    assert await search.outcome() == ({}, False, [], [], ["parked"], 1)
    theirs = _Search(monkeypatch, _READS_SHADOW)
    theirs.written = [("n~derived", 9, "human:bo", True)]
    assert await theirs.outcome() == ({}, False, [], [], [], 1)


async def test_the_callers_own_labelled_write_past_the_deadline_answers_projection_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's labelled write in "n~derived" is still owed, and the gap statement of
    "n" takes a second. Fails when the wait for the caller's revision does not end at the
    one deadline the search set before its first read, LOOM_PG_PROJECTION_WAIT_MS from
    then, or when a wait that ends there does not answer 503 PROJECTION_BEHIND."""
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 5_000)
    monkeypatch.setattr(pg_validation, "time", clock)
    monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": _ME)
    search = _Search(monkeypatch, _READS_SHADOW)
    search.written = [("n~derived", 9, _ME, False)]
    gap = pg.fetch

    async def slow_gap(sql: str, *args: Any) -> list[dict[str, Any]]:
        clock.advance(1.0)
        return await gap(sql, *args)

    async def behind(
        org: str, namespace: str, through: int, *, deadline: float, seqs: Any, **_: Any
    ) -> None:
        search.waited.append((namespace, through, list(seqs), deadline))
        raise ProjectionBehindError("behind")

    monkeypatch.setattr(pg, "fetch", slow_gap)
    monkeypatch.setattr(pg_validation, "wait_searchable", behind)
    with pytest.raises(ProjectionBehindError) as refused:
        await search.outcome()
    assert (refused.value.code, refused.value.status_code) == ("PROJECTION_BEHIND", 503)
    assert search.waited == [("n~derived", 9, [9], 105.0)]


@pytest.mark.parametrize("cap_s", [None, 0.5])
@pytest.mark.parametrize("owed", [1, 3], ids=["overlaid", "past_cap"])
async def test_a_name_read_whole_is_overlaid_or_waited_for_beside_one_the_scope_narrows(
    monkeypatch: pytest.MonkeyPatch, owed: int, cap_s: float | None
) -> None:
    """The caller reads "m" whole and "n" through a lapsed removal. "m" holds `owed` owed
    deliveries: one is overlaid, and three, more than the cap, are waited for at its
    barrier. The gap statement takes a second and the read of the revisions of "n" the
    caller reads a quarter. Fails when "m" under the cap is not overlaid, when the gap
    statement reads "n", when "n" is not waited for by the revision the caller reads, or
    when the waits do not end at the one deadline the search set before its first read, no
    later than `cap_s` from then, which the wait of "n" moves on by the time of its private
    read alone (`admit_readable`)."""
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 5_000)
    monkeypatch.setattr(pg_validation, "time", clock)
    scope = label_scope.LabelScope(targets=("m", "n"), unheld={"n": (_ENTRY,)})
    search = _Search(monkeypatch, scope)
    gap, judge = pg.fetch, pg_memory.unpublished

    async def slow_gap(sql: str, *args: Any) -> list[dict[str, Any]]:
        clock.advance(1.0)
        return await gap(sql, *args)

    async def slow_judge(*args: Any, **kwargs: Any) -> pg_memory.Pending:
        clock.advance(0.25)
        return await judge(*args, **kwargs)

    monkeypatch.setattr(pg, "fetch", slow_gap)
    monkeypatch.setattr(pg_memory, "unpublished", slow_judge)
    for seq in range(4, 4 + owed):
        search.owe(seq, _row(f"theirs{seq}", seq, namespace="m"), namespace="m")
    _own_owed(search)
    documents, sequential, waited, *_ = await search.outcome(("m", "n"), cap_s)
    deadline = 100.0 + (cap_s or 5.0)
    if owed == 1:
        assert documents == {"m": ["theirs4"]}
        # "n" by the one revision the caller reads; the gap statement and its journal
        # statement read "m" alone.
        assert waited == [("n", 9, [9])]
        ((_, read), (_, journal)) = search.store.calls
        assert read[1] == ["m"] and journal[1] == ["m"]
        ((*_, n_deadline),) = search.waited
    else:
        assert documents == {} and sequential is True
        # "m" at its generation, "n" by the one revision the caller reads.
        assert waited == [("m", 7, None), ("n", 9, [9])]
        # The gap statement and the parked probe after the wait read "m" alone.
        ((_, read), (_, probe)) = search.store.calls
        assert read[1] == ["m"] and probe[2] == ["m"]
        m_deadline, n_deadline = (w[3] for w in search.waited)
        assert m_deadline == deadline
    assert n_deadline == deadline + 0.25


# Who said each document; only the worlds with a speaker quota read them.
_SPEAKERS = {"k": "b", "x": "a", "y": "a", "z": "a", "w": "b", "s": "b", "v": "b"}


def _stale(key: str) -> bool:
    """Whether the head of `key` no longer shows its document ("s", "s1", ...)."""
    return key.startswith("s")


def _hit(key: str, version: int, *, named: bool = False) -> _MemorySearchHit:
    """The search document ClickHouse holds of `key`, a row of "n" by `KEY`'s writer."""
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=key,
        distance=0.1,
        similarity=0.9,
        source="fact",
        version=version,
        namespace="n",
        session_id="-",
        speaker=_SPEAKERS.get(key, ""),
    )
    hit._row_identity = KEY[:3]
    if named:
        hit.score_components["named_match"] = 1.0
    return hit


async def _validated(
    search: _Search, page: list[str], tail: list[str], *, named: bool, **limits: Any
) -> tuple[Any, ...]:
    """A search of "n" with a page of two under the request's `limits`, whose ranking
    placed `page` and left `tail`: what the wait decides, then the page validation serves
    (`k` ranked by its name when `named`), its remainder, its counts and the statements
    validation sends outside private work. Binds the memos of a principal where none is
    bound."""
    if namespace_labels.scope_memo.get() is None:
        _bind_memos()
    admitted = await search.outcome()
    sent = len(search.store.calls)
    ranked = [
        _hit(k, 1 if k == "k" or _stale(k) else 3, named=named and k == "k") for k in page + tail
    ]
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", query="q", top_k=2, **limits),
        query_shape="default",
        final_hits=ranked[: len(page)],
        page_tail=ranked[len(page) :],
        candidates_total=len(ranked),
        candidate_notes=set(),
        stale_dropped=0,
        name_rejected=False,
        named_replacements=set(),
        actual_work={},
    )
    served = await pg_validation.validate(ctx)
    replacing = [h.memory_key for h in served if id(h) in ctx.named_replacements]
    return (
        admitted,
        [h.memory_key for h in served],
        [h.memory_key for h in ctx.page_tail],
        ctx.candidates_total,
        ctx.name_rejected,
        replacing,
        ctx.stale_dropped,
        len(search.store.calls) - sent,
    )


async def _three_worlds(
    monkeypatch: pytest.MonkeyPatch, ranking: list[str], *, parked: bool, **kw: Any
) -> tuple[tuple[Any, ...], tuple[Any, ...], _Search]:
    """What validation answers for `ranking` (its first two on the page) in the world
    without a newer revision of "k", and in the world where one the caller does not read
    is owed or parked; and that second world's search."""
    quiet = _Search(monkeypatch)
    quiet.heads = {key: (1 if key == "k" else 3, False) for key in ranking if not _stale(key)}
    without = await _validated(quiet, ranking[:2], ranking[2:], **kw)
    hidden_world = _Search(monkeypatch)
    hidden_world.owe(2, _hidden("k", 2), parked=parked)
    hidden_world.heads = quiet.heads | {"k": (2, True)}
    hidden = await _validated(hidden_world, ranking[:2], ranking[2:], **kw)
    return without, hidden, hidden_world


# Each world: the legs' ranking while ClickHouse holds the revision of "k" the caller reads,
# its first two on the page; the page and remainder the ranking makes once the newer
# revision is published and the legs no longer find "k"; and the request's limits. A key
# starting with "s" is stale. Under a chunk share or a speaker quota, a page with a name
# that drops a hit reads the rest of the remainder (`pg_validation._reads_on`).
_WORLDS = {
    "page": (["k", "x", "y", "z", "w"], (["x", "y"], ["z", "w"]), {"chunk_cap_share": 0.5}),
    "tail": (["x", "y", "k", "z", "w"], (["x", "y"], ["z", "w"]), {"chunk_cap_share": 0.5}),
    "beside_stale": (
        ["k", "s", "x", "y", "z", "w"],
        (["s", "x"], ["y", "z", "w"]),
        {"chunk_cap_share": 0.5},
    ),
    # The quota takes "w" for the page once "k" is gone: "y" and "z" share the speaker of
    # "x", and "w" is past the part of the remainder validation checks first.
    "speakers": (["k", "x", "y", "z", "w"], (["x", "w"], ["y", "z"]), {"per_speaker_quota": 1}),
    # The part checked first holds one fresh hit: "c" fills the place of "k".
    "short": (["k", "s1", "s2", "b", "c"], (["s1", "s2"], ["b", "c"]), {}),
    # The part checked first holds none: the page served if "k" were served holds one hit,
    # and so does the page without it.
    "run_out": (["k", "s1", "s2", "s3", "b", "c"], (["s1", "s2"], ["s3", "b", "c"]), {}),
}


@pytest.mark.parametrize(
    ("world", "named"),
    [
        ("page", False),
        ("page", True),
        ("tail", False),
        ("beside_stale", False),
        ("beside_stale", True),
        ("speakers", True),
        ("short", False),
        ("short", True),
        ("run_out", False),
    ],
)
@pytest.mark.parametrize("parked", [False, True], ids=["owed", "parked"])
async def test_a_head_the_caller_does_not_read_answers_as_no_head_and_counts_nothing(
    monkeypatch: pytest.MonkeyPatch, parked: bool, world: str, named: bool
) -> None:
    """Key "k" of "n" holds a revision the caller reads, which ClickHouse serves. In one
    world a newer revision of it carries the lapsed removal the caller does not hold, its
    delivery owed or parked; in another that revision is published, so the legs no longer
    find "k". The caller's scope leaves the key's head out, so "k" answers as a key with
    no head, as `memory.get` answers it: never served, and never counted stale. Fails
    when validation counts the hit, reads the rest of the remainder for its place in a
    statement it counts, or rejects or replaces a name in one world and not the world
    without the newer revision; or when the page it serves, its remainder or the
    candidates differ from the world where that revision is published, in worlds where the
    refill picks what the ranking would (a page with no name under a speaker quota does
    not: it fills a place in rank order)."""
    ranking, (page, tail), limits = _WORLDS[world]
    without, hidden, hidden_world = await _three_worlds(
        monkeypatch, ranking, parked=parked, named=named, **limits
    )
    published = _Search(monkeypatch)
    published.heads = hidden_world.heads
    after = await _validated(published, page, tail, named=named, **limits)
    # What validation decides, counts and sends is the world's without the newer revision.
    assert hidden[0] == without[0] and hidden[4:] == without[4:]
    # What it serves, the page's remainder and the candidates are the published world's.
    assert hidden[1:4] == after[1:4]
    assert "k" not in hidden[1] + hidden[2]
    # Where only the place of "k" sends the page on or leaves it short, the rest is read
    # privately, apart from the request's label scopes and memos.
    reads_apart = world in ("short", "run_out") or named and world in ("page", "speakers")
    assert hidden_world.private == [True] * reads_apart


@pytest.mark.parametrize(
    ("world", "named"),
    [("page", False), ("page", True), ("beside_stale", True), ("short", False)],
)
@pytest.mark.parametrize(
    "shadow", [(2, True), (4, False)], ids=["live_in_the_shadow", "deleted_there_since"]
)
async def test_a_key_moved_to_a_head_the_caller_does_not_read_under_its_other_name_counts_nothing(
    monkeypatch: pytest.MonkeyPatch, shadow: tuple[int, bool], world: str, named: bool
) -> None:
    """Key "k" of "n" holds a revision the caller reads, which ClickHouse serves to a leg
    the overlay does not reach. In one world a labelled write the caller does not read
    stored the key's next revision in "n~derived" and deleted the key's head under "n", as
    a write under the other name does (`labels.supersede_other_name`), neither published
    yet; in the second case that revision was deleted since, under a newer version than the
    deletion under "n". The key is one row across the two names, so its head is the one
    the caller's scope leaves out, and "k" answers as a key with no head, as under one name.
    Fails when validation counts the hit stale, reads the rest of the remainder for its
    place in a statement it counts, or rejects or replaces a name in that world and not the
    world without the labelled write; or when it serves "k", or its page, remainder or
    candidates differ from the world where both revisions are published."""
    ranking, (page, tail), limits = _WORLDS[world]
    whole = label_scope.LabelScope(targets=("n",))
    quiet = _Search(monkeypatch, whole)
    quiet.heads = {key: (1 if key == "k" else 3, False) for key in ranking if not _stale(key)}
    without = await _validated(quiet, ranking[:2], ranking[2:], named=named, **limits)
    moved_world = _Search(monkeypatch, whole)
    moved_world.heads = {key: head for key, head in quiet.heads.items() if key != "k"}
    moved_world.deleted = {"k": (3, True)}
    moved_world.shadow = {"k": shadow}
    moved = await _validated(moved_world, ranking[:2], ranking[2:], named=named, **limits)
    published = _Search(monkeypatch, whole)
    published.heads = moved_world.heads
    after = await _validated(published, page, tail, named=named, **limits)
    assert moved[4:] == without[4:]
    assert moved[1:4] == after[1:4]
    assert "k" not in moved[1] + moved[2]


@pytest.mark.parametrize(
    ("deleted", "shadow"),
    [((3, True), (2, False)), ((20, False), (30, True))],
    ids=["moved_after_a_deletion_there", "plain_deletion"],
)
async def test_a_deletion_the_caller_reads_decides_whatever_the_other_name_holds(
    monkeypatch: pytest.MonkeyPatch, deleted: tuple[int, bool], shadow: tuple[int, bool]
) -> None:
    """The key's head under "n" is a deletion the caller reads, and its head under
    "n~derived" is one the caller's scope leaves out. In the first case a move made the
    deletion under "n" after the head under "n~derived" was deleted; in the second the
    deletion under "n" is a plain one, not a move's, and a labelled write stored the key
    under "n~derived" since. The deletion under "n" decides in both, as in the world with
    no head under the other name. Fails when the hit answers as one of a key with no head
    there, counted in no `stale_dropped`."""
    worlds = []
    for other in ({}, {"k": shadow}):
        search = _Search(monkeypatch, label_scope.LabelScope(targets=("n",)))
        search.heads = {"x": (3, False), "y": (3, False)}
        search.deleted, search.shadow = {"k": deleted}, other
        worlds.append(await _validated(search, ["k", "x"], ["y"], named=False))
    assert worlds[0][1:] == worlds[1][1:]
    assert worlds[1][6] == 1


@pytest.mark.parametrize("parked", [False, True], ids=["owed", "parked"])
async def test_what_the_private_read_drops_is_not_served_and_stays_uncounted(
    monkeypatch: pytest.MonkeyPatch, parked: bool
) -> None:
    """A page with a name under a speaker quota of one loses "k", and only its place sends
    the page on: the private read finds "s" stale, which the quota would seat beside "x".
    Fails when "s" is served, counted in `stale_dropped`, taken from the remainder or from
    `candidates_total`, or when what validation decides and sends differs from the world
    without the newer revision of "k"."""
    without, hidden, hidden_world = await _three_worlds(
        monkeypatch, ["k", "x", "y", "z", "s", "v"], parked=parked, named=True, per_speaker_quota=1
    )
    assert hidden[1:4] == (["x", "v"], ["y", "z", "s"], 5)
    assert hidden[6] == 0 and hidden_world.private == [True]
    assert hidden[0] == without[0] and hidden[4:] == without[4:]


@pytest.mark.parametrize("parked", [False, True], ids=["owed", "parked"])
async def test_each_pass_of_a_request_reads_privately_from_copies_of_its_own(
    monkeypatch: pytest.MonkeyPatch, parked: bool
) -> None:
    """A request whose search runs twice, as a consistency reread or an iterative retry
    does: in each pass a page with a name under a speaker quota of one loses "k", and only
    its place sends the page on, so validation reads the rest privately. Fails when the
    second pass's private read reads a memo the first one filled, or one a read outside
    private work reads: it would take a scope or an answer that read made in place of the
    statements it would send, and judge as that read did rather than as the request did."""
    from server.auth import context

    hidden_world = _Search(monkeypatch)
    hidden_world.owe(2, _hidden("k", 2), parked=parked)
    hidden_world.heads = {key: (2, True) if key == "k" else (3, False) for key in "kxyzw"}
    with request_work.http_owner({}):
        request_work.begin()
        degradations.begin()
        # Bound as the op endpoint binds a caller: with no principal, a scope built anew
        # binds None in both passes, and the check would take two Nones for one shared memo.
        context.set_current_auth(_READER)
        try:
            pages = [
                await _validated(
                    hidden_world, ["k", "x"], ["y", "z", "w"], named=True, per_speaker_quota=1
                )
                for _ in range(2)
            ]
        finally:
            context.set_current_auth(None)
    assert [page[1:4] for page in pages] == [(["x", "w"], ["y", "z"], 4)] * 2
    assert hidden_world.private == [True, True]


# `label_scope.scope` as the server calls it, before `_Search` stands in for it.
_LABEL_SCOPE = label_scope.scope


@pytest.mark.parametrize("case", ["judged", "unjudged_fails", "unjudged_admits"])
async def test_the_private_read_judges_as_the_request_did_and_notes_nothing(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A reader's request reads "n", whose shadow holds a set that carries items. A page
    with a name under a speaker quota of one loses "k", so validation reads the rest of
    the remainder privately and builds the label scope of "n" again. "judged": the
    request's own scope loads and checks the set's items, and a later check fails, as a
    plan whose read fails does: it marks the request a mirrored read, notes it degraded
    and leaves its per-item entry with no count. "unjudged": only the private read's scope
    reads the set, as a scope over targets no read of the request built does, and its
    check fails, which it could not verify, or admits the reader. A check that fails
    withholds a copy past its source's recheck age first, as a plan's confirm counts one no
    source answers for. The request runs under a narrowed audience, with an open tally of
    what it withheld, and a clamp, so each check reads the limits of the set's collection,
    as the installed check does; a later read of the request reads them too. The private
    read's build of the scope finds rows the audience withheld for their label and rows it
    cut that no read counts, and notes a namespace the audience cut. Fails when the private
    read loads or checks again what the request judged, or when the run's record of what
    the scopes let in, the checks a repeat of the call must pass, the per-item entry, the
    request's marks, its degradations, the tally, the namespaces the audience cut or the
    limits statements the request sends differ from the world without the newer revision of
    "k"; or when a check the private read could not verify does not mark the answer the
    server's, there and in a check the request runs around the search, or one it verified
    does."""
    from server.auth import authz, context, fail_closed, reach
    from server.core import naming, per_item_scope
    from server.core.label_scope import ItemRef, ItemsChecked
    from server.core.per_item_scope import RECALL_LIMIT, Items, PerItemScope, Rows
    from server.identity.store import namespaces as namespaces_repo
    from server.knowledge.app import coverage_tally, source_access

    shadow = naming.shadow_of("n")
    carried = namespace_labels.ShadowSet(31, ("n#0",), 131, 2)
    items = [ItemRef("acl-" + "a" * 24, f"https://docs.example.com/{n}") for n in "ab"]
    loads: list[list[int]] = []
    checks: list[list[ItemRef]] = []
    # The limits statements a world sends outside private work.
    limits_sent: list[list[str]] = []
    # The check from which each fails, 0 for none.
    fails_from = {"judged": 2, "unjudged_fails": 1, "unjudged_admits": 0}[case]

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        loads.append(list(ids))
        return [(i, item.mirror, item.source_uri) for i in ids for item in items]

    async def per_item_limits(org: str, collections: Any, **_: Any) -> dict[str, Any]:
        if not diagnostics.codes_only():
            limits_sent.append(list(collections))
        return {}

    async def check(org: str, asked: Any) -> ItemsChecked:
        checks.append(list(asked))
        # The limits of the items' collection bound what the clamp lets the request serve.
        await source_access.refused_collections(org, ["m"])
        if fails_from and len(checks) >= fails_from:
            coverage_tally.add_withheld(
                "recheck_unavailable", [(asked[0].mirror, asked[0].source_uri)]
            )
            degradations.partial("knowledge", "mirror_unread")
            request_work.mark_mirrored()
            raise RuntimeError("the source's lists are unread")
        return ItemsChecked(frozenset(asked))

    async def removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def built(auth: Any, org: str, targets: Any, removals: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={"n": (_ENTRY,)})

    async def with_shadows(
        org: str, scope: label_scope.LabelScope, **_: Any
    ) -> label_scope.LabelScope:
        if case != "judged" and not diagnostics.codes_only():
            return scope
        # As the gate's read of "m", a namespace the set names, notes its admission, here
        # through a platform grant.
        authz.note_admitted(context.current_auth(), org, "m", Role.VIEWER)
        request_work.note_platform_access(org, "m")
        # The set is let in where its items' check admitted the reader.
        read = await namespace_labels._readable_item_sets(org, [carried], with_items=False)
        admitted = (carried.label_set_id,) if carried.item_set_id in read.read else ()
        if not diagnostics.codes_only():
            return replace(scope, shadows={shadow: admitted})
        # The private read's build finds rows the audience withheld for their label and rows
        # it cut that no read counts, and cuts a namespace, as a build that reads a set the
        # legs' build did not can.
        reach.note_withheld("m")
        return replace(scope, shadows={shadow: admitted}, withhold={shadow: (31,)}, uncounted=True)

    ranking = ["k", "x", "y", "z", "w"]

    narrowed = reach.Reach(org="o", person="ana", audience=reach.Audience("group", "eng"))
    clamped = PerItemScope(
        Items.ADMITTED, Rows.ADMITTED, counts=True, clamp=frozenset({RECALL_LIMIT})
    )

    async def answered(search: _Search) -> tuple[Any, ...]:
        loads.clear()
        checks.clear()
        limits_sent.clear()
        monkeypatch.setattr(label_scope, "scope", _LABEL_SCOPE)
        with request_work.http_owner({}):
            bag = request_work.begin()
            degradations.begin()
            fail_closed.reset()
            context.set_current_auth(_READER)
            # As the op endpoint binds a request's scope, with its own reads of the limits.
            per_item_scope.bind(clamped)
            try:
                with (
                    reach.bound(narrowed),
                    coverage_tally.collect() as tally,
                    per_item_scope.counting_rows(),
                    request_work.handler_checks_noted(),
                    request_work.collect_served() as served,
                ):
                    # The legs' scope of "n".
                    await label_scope.scope("o", ["n"])
                    page, heard = await fail_closed.noting_unverified(
                        _validated(
                            search, ranking[:2], ranking[2:], named=True, per_speaker_quota=1
                        )
                    )
                    # A later read of the request reads the limits of the set's collection.
                    await source_access.refused_collections("o", ["m"])
                    entry = per_item_scope.applied_entry()
                    uncounted = per_item_scope.uncounted()
                    noted = (
                        served.admitted,
                        request_work.handler_checks(),
                        request_work.take_platform_access(),
                    )
                    audience = (
                        tally.counts(),
                        tally.audience_uncounted,
                        tally.labels_taken,
                        reach.withheld_namespaces(),
                    )
            finally:
                context.set_current_auth(None)
        marks = (bag.mirror_marked, bag.answered_unverified, degradations.current())
        return (
            page[1:4],
            noted,
            entry,
            uncounted,
            marks,
            (len(loads), len(checks)),
            audience,
            heard,
            limits_sent[:],
        )

    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_item_check", check)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_scope", built)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr(namespaces_repo, "per_item_limits", per_item_limits)
    quiet = _Search(monkeypatch)
    quiet.heads = {key: (1 if key == "k" else 3, False) for key in ranking}
    without = await answered(quiet)
    hidden_world = _Search(monkeypatch)
    hidden_world.owe(2, _hidden("k", 2))
    hidden_world.heads = quiet.heads | {"k": (2, True)}
    hidden = await answered(hidden_world)
    assert hidden_world.private == [True]
    assert without[0] == (["k", "x"], ["y", "z", "w"], 5)
    assert hidden[0] == (["x", "w"], ["y", "z"], 4)
    # The request judged the set once, and the private read judges it again only where
    # no read of the request did.
    assert without[5] == ((1, 1) if case == "judged" else (0, 0)) and hidden[5] == (1, 1)
    judged = case == "judged"
    noted = (
        {shadow: {31}} if judged else {},
        {("o", "m"): ("VIEWER", int(Role.VIEWER))} if judged else {},
        [("o", "m")] if judged else [],
    )
    assert without[1:5] == (noted, None, False, (False, False, []))
    # Only a check the private read could not verify marks the answer the server's.
    unverified = case == "unjudged_fails"
    assert hidden[1:4] == without[1:4] and hidden[4] == (False, unverified, [])
    # The tally and the audience's cut, what a check around the search hears, and the
    # limits statements sent: the request reads the limits once.
    names = ("audience", "heard", "limits sent")
    noted_apart = (({}, False, set(), frozenset()), False, [["m"]])
    assert dict(zip(names, without[6:], strict=True)) == dict(zip(names, noted_apart, strict=True))
    assert dict(zip(names, hidden[6:], strict=True)) == dict(
        zip(names, (without[6], unverified, without[8]), strict=True)
    )


async def test_under_clickhouse_alone_nothing_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fetch(*_: Any) -> Any:
        raise AssertionError("no Postgres statement under ClickHouse")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg, "fetch", _fetch)
    assert await overlay.admit("o", ["n"], None) == ({}, False)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_search_scores_an_owed_row_without_waiting(postgres: _PG, tmp_path: Path) -> None:
    """ClickHouse holds nothing of the key yet: the search serves it, scored, at once."""
    postgres.records = [_record("n", 3, _row("k", 10)), _record("n", 4, None)]
    overlays, _ = await overlay.admit("o", ["n"], None)
    q = SearchQuery(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        scope="private",
        embedding_model="m",
        query_vec=_vector(5),
        query_text="deploy window",
        top_k=5,
        search_mode="semantic",
        key_axis=False,
        execution_planes=("fact",),
        overlay=overlays["n"],
    )
    (hit,) = await vector_search(q, ch=_Legs(FieldBoundCH(tmp_path, *EMBEDDINGS)))
    assert (hit.memory_key, hit.version) == ("k", 10)
    assert hit.distance == pytest.approx(0.0, abs=1e-3)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_document_its_writer_inserted_stays_served_while_its_revision_is_owed(
    tmp_path: Path,
) -> None:
    """A restore, a merge or a summary's copy commits its revision owing its search
    document with no vectors staged and inserts that document itself, at the revision's
    version: the search serves it until the lane settles the revision."""
    stored = FieldBoundCH(tmp_path, *EMBEDDINGS)
    await stored.insert("loom.memory_embeddings", [_document("k1", _vector(5), 20)])
    overlaid = overlay.overlay_of([_gap_row(1, SET, _row("k1", 20))])
    assert overlaid.documents == ()  # so the hit is ClickHouse's
    hits = await vector_search(_query(overlaid, "semantic", False), ch=_Legs(stored))
    assert [(h.memory_key, h.version) for h in hits] == [("k1", 20)]
