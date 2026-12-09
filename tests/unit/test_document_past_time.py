"""What the block of a document read at a past time or by revision states: whether the
instant it names is settled, whether a delete in the second asked decides the answer,
and whether a search read every passage live then.

The statement that finds the documents a search does not read runs on clickhouse-local
against the real `loom.chunks` and `loom.chunk_supersessions`; that case skips without
the `clickhouse` binary.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.datetimes import utc_now
from server.core.past_time import record_bound_ns, settle_seconds
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeSearchInput
from server.knowledge.app import copy_freshness, document_reads, past_time
from server.knowledge.app import knowledge_search as live
from server.knowledge.store import documents as documents_store
from server.knowledge.store import past_time as past_store
from server.knowledge.store.documents import DocumentRow
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS, URI = "acme", "team", "notes/plan.md"
TODAYS, EARLIER = "model-now", "model-before"


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """The time a read takes as now, held still, in a namespace that stores ingestions
    older than any time asked, with no retention window, erasure, restore or withheld
    copy."""
    held = utc_now()
    monkeypatch.setattr(past_time, "utc_now", lambda: held)
    monkeypatch.setattr(past_time, "namespace_retention_days", AsyncMock(return_value=0))
    monkeypatch.setattr(past_time.ledger_reads, "unfinished_reaching", AsyncMock(return_value=[]))
    monkeypatch.setattr(copy_freshness, "hidden", AsyncMock(return_value=False))
    monkeypatch.setattr(past_store, "retained_from", AsyncMock(return_value=1))
    monkeypatch.setattr(past_store, "restores_after", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retirements", AsyncMock(return_value={}))
    monkeypatch.setattr(past_store, "retired_in_second", AsyncMock(return_value=0))
    return held


def _stamp(now: datetime, seconds_ago: float) -> int:
    return record_bound_ns(now - timedelta(seconds=seconds_ago))


def _head(now: datetime, version: int, revision: int, **over: Any) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        doc_id="doc-1",
        content="text",
        version=version,
        ingested_at=now,
        revision=revision,
        **over,
    )


def _passage(now: datetime, version: int, revision: int) -> dict[str, Any]:
    return {
        "chunk_idx": 0,
        "content": "text",
        "chunk_metadata": f'{{"revision": {revision}}}',
        "doc_version": version,
        "ingested_at": now,
        "user_id": "-",
    }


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
    stamp = _stamp(now, seconds_ago)
    head = _head(now, stamp + 1, revision=2)
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=head))
    monkeypatch.setattr(
        past_store, "passages_of_revision", AsyncMock(return_value=[_passage(now, stamp, 1)])
    )
    for revision, level in ((2, "exact"), (1, "identified")):
        got = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, revision=revision)
        )
        block = got.history_coverage
        assert block is not None and (got.found, got.as_recorded) == (True, level)
        assert block.precision.settled is settled
        assert ("pending" in [g.reason for g in block.gaps]) is not settled


@pytest.mark.parametrize(
    ("asked_ms", "gaps"),
    [(700, []), (200, [("below_precision", 1)])],
    ids=["at or after the delete's stamp", "earlier in the delete's second"],
)
async def test_a_delete_in_the_second_asked_is_flagged_when_the_second_decides(
    now: datetime, monkeypatch: pytest.MonkeyPatch, asked_ms: int, gaps: list[Any]
) -> None:
    """A deleted document's row carries the delete's own stamp, in nanoseconds. Fails
    when a read at or after that stamp lists `below_precision` (the stamp says the
    document was deleted by then), or when a read earlier in that second, which only
    the retirement's second answers, does not list it."""
    second = (now - timedelta(days=1)).replace(microsecond=0)
    deleted = _head(
        now,
        record_bound_ns(second + timedelta(milliseconds=500)),
        revision=1,
        superseded_at=second.replace(tzinfo=None),
    )
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=deleted))
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    # The delete retired every ingestion in that second: none is live at a time in it.
    monkeypatch.setattr(past_store, "passages_at", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "model_at", AsyncMock(return_value=""))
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
    assert [(g.reason, g.count) for g in got.history_coverage.gaps] == gaps


@pytest.mark.parametrize("unsearched", [True, False])
async def test_a_search_says_when_passages_of_then_are_under_another_model(
    now: datetime, monkeypatch: pytest.MonkeyPatch, unsearched: bool
) -> None:
    """Fails when a search at a past time whose namespace held, at that time, a
    document with no passage under today's embedding model answers a complete block:
    the legs read today's model alone, so the search did not read that document."""
    asked: list[tuple[Any, ...]] = []

    async def unsearched_at(*args: Any) -> bool:
        asked.append(args)
        return unsearched

    async def resolve(input: KnowledgeSearchInput) -> SimpleNamespace:
        return SimpleNamespace(input=input)

    embedder = SimpleNamespace(model_name=TODAYS, embed=AsyncMock(return_value=[0.0]))
    monkeypatch.setattr(past_store, "unsearched_at", unsearched_at, raising=False)
    monkeypatch.setattr(live, "resolve_search", resolve)
    monkeypatch.setattr(live, "_rerank_endpoint", lambda _input: "")
    monkeypatch.setattr(past_time, "get_embedder", lambda: embedder)
    monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[]))
    at = now - timedelta(days=1)
    out = await past_time.search_past(
        KnowledgeSearchInput(org=ORG, namespace=NS, query="tide tables", known_as_of=at)
    )
    assert out.results == [] and out.coverage is not None
    assert [(g.reason, g.count) for g in out.coverage.gaps] == (
        [("cut", None)] if unsearched else []
    )
    assert out.coverage.complete is not unsearched
    k = record_bound_ns(at)
    assert asked == [(ORG, NS, TODAYS, k, at.replace(microsecond=0, tzinfo=None))]


def _chunk(uri: str, version: int, model: str, namespace: str = NS) -> str:
    """One embedded chunk of `uri` written at the stamp `version` under `model`."""
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx, "
        f"doc_version, content, embedding_dim, embedding) VALUES ('{ORG}', '{namespace}', "
        f"'{model}', '{uri}', 0, {version}, 'text', 3072, "
        "arrayWithConstant(3072, toBFloat16(0.1)))"
    )


def _retired(uri: str, version: int, model: str, at: str) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('{ORG}', '{NS}', '{model}', '{uri}', {version}, "
        f"toDateTime('{at}', 'UTC'))"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_statement_finds_a_document_live_then_under_another_model_alone() -> None:
    """The statement on the real tables. A document written under the earlier model and
    written again under today's after the change is not read by a search at a time
    before the change, and is read at a time after it. Fails when the statement counts
    a document that also had passages under today's model then, one written after the
    time asked, one retired by it or another namespace's."""
    change = datetime(2031, 5, 1, 12, 0, 0)
    before, after = change - timedelta(hours=1), change + timedelta(hours=1)
    written, rewritten = record_bound_ns(change - timedelta(days=1)), record_bound_ns(change)

    def read(at: datetime, *rows: str) -> bool:
        ch = LocalCH(
            "SET enable_quantized_codec = 1", ddl("chunks"), ddl("chunk_supersessions"), *rows
        )
        return past_store.unsearched_at(ORG, NS, TODAYS, record_bound_ns(at), at, ch=ch)

    moved = [
        _chunk("moved", written, EARLIER),
        _retired("moved", written, EARLIER, f"{change:%Y-%m-%d %H:%M:%S}"),
        _chunk("moved", rewritten, TODAYS),
    ]
    assert await read(before, *moved) is True
    assert await read(after, *moved) is False
    # Nothing but today's model, at either time.
    assert await read(before, _chunk("plain", written, TODAYS)) is False
    # Passages under both models at the time asked: the search reads the document.
    both = [_chunk("both", written, EARLIER), _chunk("both", written, TODAYS)]
    assert await read(before, *both) is False
    # Retired by the time asked, written after it, or in another namespace.
    gone = [
        _chunk("retired", written, EARLIER),
        _retired("retired", written, EARLIER, f"{before - timedelta(hours=1):%Y-%m-%d %H:%M:%S}"),
        _chunk("later", rewritten, EARLIER),
        _chunk("elsewhere", written, EARLIER, namespace="other"),
    ]
    assert await read(before, *gone) is False
