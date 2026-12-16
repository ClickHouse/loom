"""Under the Postgres authority a search reads its namespaces' gap, every revision
ClickHouse may not hold yet, before any leg (`pg_memory.gap`), and scores the search
documents the lanes will send for it beside the fact leg instead of waiting for them
(`server.memory.app.search.overlay`)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.embedding
from server.core import pg, unconfirmed
from server.memory.app.retrieval import vector_search
from server.memory.app.search import overlay, pg_validation
from server.memory.domain.content_keys import seal_row
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.domain.search_types import SearchQuery
from server.memory.store import pg_memory
from server.memory.store.rows import MemoryRow, build_memory_version_row
from server.observability import degradations, pg_pipeline
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, FieldBoundCH
from tests.unit.test_gap_leg import _document, _Legs, _query, _vector

_NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
SET = pg_memory.MEMORY_ROW | pg_memory.SEARCH_DOC | pg_memory.AUDIT_ROW
# A copy (a pin, a touch, a status), and a memory.delete of an embedded type, which owes
# no retirement of the vectors below it.
COPY = DELETE = pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW
# A tombstone a restore's reconcile republishes (`republish_targets`).
REPUBLISHED_TOMBSTONE = pg_memory.MEMORY_ROW | pg_memory.OLD_VECTORS | pg_memory.AUDIT_ROW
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
) -> Any:
    return pg_memory.GapRow(seq, targets, parked, row, staged, row if head is _HEAD else head)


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


def test_a_republished_tombstone_replaces_the_documents_below_it() -> None:
    deleted = _row("k", 11, tombstoned_at=_NOW)
    overlaid = overlay.overlay_of([_gap_row(1, REPUBLISHED_TOMBSTONE, deleted)])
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
        # The journal's statement: a row for each delivery asked for.
        asked = set(zip(args[1], args[2], strict=True))
        return [r for r in self.records if (r["namespace"], r["seq"]) in asked]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return self.value


def _record(namespace: str, seq: int | None, row: dict[str, Any] | None, **over: Any) -> Any:
    """One row of the gap statement as Postgres returns it; its namespace holds an owed
    delivery unless `owing` says otherwise."""
    staged = _staged(5)
    record = {
        "namespace": namespace,
        "generation": 7,
        "seq": seq,
        "committed_at": _NOW if seq is not None else None,
        "targets": SET if seq is not None else None,
        "parked": False if seq is not None else None,
        "owing": True if seq is not None else None,
        "row": None if row is None else _head(row),
        "content_key": None,
        "head_seq": seq,
        "head": None,
        "head_content_key": None,
        "staged_agent": "a",
        "staged_user_id": "u",
        "staged_session_id": "-",
        "embedding_model": "m",
        "embedding": pg_memory.bfloat16_bytes(staged.embedding),
        "key_embedding": pg_memory.bfloat16_bytes(staged.key_embedding),
        "conflict_checked_at": None,
        "marked": None,
    }
    return {**record, **over}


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
    unconfirmed marker of the namespaces, from one snapshot: a marker read on its own could
    miss a delivery cleared, and marked, between the two. A namespace with nothing owed
    still answers. The journal rows of the gap come from a second statement, by the commit
    times the first read, with the markers of their namespaces read again. On
    SharedMergeTree a marker makes the pass read sequentially."""
    monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", True, {}))
    postgres.records = [
        _record("n", 3, _row("k", 10), marked=7),
        _record("m", None, None, marked=7),
    ]
    overlays, sequential = await overlay.admit("o", ["n", "m"], None)
    (sql, args), (journal, sent) = postgres.calls
    assert pg_memory._OWED_DELIVERY in sql and pg_memory._PARKED_DELIVERY in sql
    assert unconfirmed.TABLE in sql and "u.namespace = mn.namespace" in sql
    assert "memory_journal" not in sql and "memory_vector_stage" not in sql
    assert args == ("o", ["n", "m"], pg_memory.SEARCHED, 3)
    assert "j.committed_at = ANY($4::timestamptz[])" in journal and unconfirmed.TABLE in journal
    assert sent == ("o", ["n"], [3], [_NOW])
    assert sequential is True and list(overlays) == ["n"]
    (document,) = overlays["n"].documents
    assert document["embedding"] == pg_memory.bfloat16_floats(pg_memory.bfloat16_bytes(_vector(5)))


async def test_a_marker_only_the_journals_statement_saw_makes_the_pass_sequential(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delivery cleared between the two statements took its staged vectors with it, so
    ClickHouse serves its row: the marker its clear left counts as the first statement's."""
    monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", True, {}))
    first = _record("n", 3, _row("k", 10))
    postgres.records = [first]
    fetch = postgres.fetch

    async def _cleared_between(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "memory_journal" in sql:
            postgres.records = [{**first, "embedding": None, "key_embedding": None, "marked": 8}]
        return await fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", _cleared_between)
    overlays, sequential = await overlay.admit("o", ["n"], None)
    assert sequential is True and overlays["n"].documents == ()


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


async def test_on_self_managed_replicas_a_marker_is_confirmed_before_the_legs(
    postgres: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica may not show yet what another acknowledged: the markers up to the newest
    the gap read saw are confirmed, as at the barrier, and nothing owed is waited for."""
    monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", False, {}))
    confirmed: list[tuple[Any, ...]] = []

    async def _confirm(
        org: str, namespaces: Any, marked: int, behind: Any, *_: Any, **__: Any
    ) -> None:
        confirmed.append((org, list(namespaces), marked, dict(behind)))

    monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
    postgres.records = [_record("n", 3, _row("k", 10), marked=7)]
    overlays, sequential = await overlay.admit("o", ["n"], None)
    assert confirmed == [("o", ["n"], 7, {})]
    assert sequential is True and list(overlays) == ["n"]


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


def _head(row: dict[str, Any]) -> dict[str, Any]:
    """A journal row or a head as the gap statement returns it: its typed columns and its
    row."""
    return {**{col: row[col] for col in TYPED_HEAD_FIELDS}, "row": pg_memory.encode_row(row)}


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
            seal_row(_row("k", 10), old_key),
            content_key=old_key,
            head_seq=4,
            head=_head(seal_row(tagged, new_key)),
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
