"""A knowledge write embeds only the inputs whose vector its namespace's live chunks do not
hold under the embedder's model (`server.knowledge.app.vector_reuse`): the write's own
addresses are read first, the namespace only for a few inputs still missing, and a lookup
that fails embeds what it did not find."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.embedding.alias import AliasEmbedder
from server.knowledge.app import vector_reuse
from server.knowledge.app.vector_reuse import PROBE_MAX, embed_reusing
from server.knowledge.domain.chunking import Chunk, embed_input_digest, embedding_text
from server.knowledge.store import chunks as chunks_repo
from server.observability import metrics
from tests.unit.ch_fake import RecordingCH
from tests.unit.embedder_tokens import TokenEmbedder, unit_vector

ORG, NS, URI = "acme", "handbook", "doc://handbook/returns.md"


class _Lookups:
    """`vectors_by_input` over `stored` ({digest: vector}), recording each call's model,
    width, digests and addresses; `fail` raises `error` from the call of that index on."""

    def __init__(
        self,
        stored: dict[str, list[float]],
        fail: int | None = None,
        error: Exception | None = None,
    ) -> None:
        self.stored = stored
        self.fail = fail
        self.error = error or ConnectionError("the store did not answer")
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        org: str,
        namespace: str,
        model: str,
        dim: int,
        shas: list[str],
        *,
        source_uris: list[str] | None = None,
        **_: Any,
    ) -> dict[str, list[float]]:
        self.calls.append(
            {"scope": (org, namespace), "model": (model, dim), "shas": shas, "at": source_uris}
        )
        if self.fail is not None and len(self.calls) > self.fail:
            raise self.error
        return {s: self.stored[s] for s in shas if s in self.stored}


class _Counter:
    def __init__(self) -> None:
        self.added: list[tuple[int, dict[str, str]]] = []

    def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
        self.added.append((amount, dict(attributes or {})))


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Counter]:
    """The two reuse counters, as recorded."""
    seen = {"reuse": _Counter(), "saved": _Counter()}
    monkeypatch.setattr(metrics, "_embed_reuse", seen["reuse"])
    monkeypatch.setattr(metrics, "_embed_calls_saved", seen["saved"])
    return seen


def _texts(n: int, tag: str = "") -> list[str]:
    return [f"Section {i}{tag}\n\nRefunds are issued within {i} days." for i in range(n)]


def _stored_of(texts: list[str], dim: int = 8) -> dict[str, list[float]]:
    return {embed_input_digest(t): unit_vector(t, dim) for t in texts}


def _reusing(
    monkeypatch: pytest.MonkeyPatch, lookups: _Lookups, texts: list[str], **kw: Any
) -> tuple[TokenEmbedder, vector_reuse.Embedded]:
    embedder = kw.pop("embedder", None) or TokenEmbedder()
    monkeypatch.setattr(chunks_repo, "vectors_by_input", lookups)
    kw.setdefault("source_uris", [URI])
    kw.setdefault("path", "upsert")
    got = asyncio.run(embed_reusing(ORG, NS, embedder, texts, **kw))
    return embedder, got


def test_inputs_all_stored_send_no_embedding_call(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    texts = _texts(5)
    embedder, got = _reusing(monkeypatch, _Lookups(_stored_of(texts)), texts)
    assert embedder.calls == []
    assert (got.reused, got.embedded) == (5, 0)
    assert got.vectors == [unit_vector(t, 8) for t in texts]
    labels = {"path": "upsert", "model": metrics.UNLISTED_MODEL}
    assert counted["reuse"].added == [(5, {**labels, "outcome": "hit"})]
    assert counted["saved"].added == [(1, labels)]


def test_only_the_missing_inputs_are_embedded_and_the_vectors_keep_input_order(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    texts = _texts(6)
    stored = _stored_of(texts[::2], dim=8)
    stored = {d: [x * 2 for x in v] for d, v in stored.items()}  # told apart from fresh ones
    embedder, got = _reusing(monkeypatch, _Lookups(stored), texts)
    assert embedder.calls == [texts[1::2]]
    assert (got.reused, got.embedded) == (3, 3)
    for i, (text, vector) in enumerate(zip(texts, got.vectors, strict=True)):
        fresh = unit_vector(text, 8)
        assert vector == ([x * 2 for x in fresh] if i % 2 == 0 else fresh)
    assert sorted(n for n, _ in counted["reuse"].added) == [3, 3]
    assert counted["saved"].added == []


def test_identical_inputs_of_one_call_are_embedded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Shipping\n\nOrders leave the warehouse within two days."
    embedder, got = _reusing(monkeypatch, _Lookups({}), [text, "other", text])
    assert embedder.calls == [[text, "other"]]
    assert got.vectors[0] == got.vectors[2] == unit_vector(text, 8)
    assert (got.reused, got.embedded) == (0, 2)


def test_a_tally_sums_the_reused_and_embedded_inputs_of_the_calls_inside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call inside `tally()` is not counted, when one outside it is, or when
    a tally reads another's counts."""
    texts = _texts(4)
    monkeypatch.setattr(chunks_repo, "vectors_by_input", _Lookups(_stored_of(texts[:3])))
    embedder = TokenEmbedder()

    async def calls() -> tuple[vector_reuse.Tally, vector_reuse.Tally]:
        await embed_reusing(ORG, NS, embedder, texts, source_uris=[URI], path="rechunk")
        with vector_reuse.tally() as first:
            await embed_reusing(ORG, NS, embedder, texts, source_uris=[URI], path="rechunk")
            await embed_reusing(ORG, NS, embedder, texts[:2], source_uris=[URI], path="rechunk")
        with vector_reuse.tally() as second:
            await embed_reusing(ORG, NS, embedder, [texts[3]], source_uris=[URI], path="rechunk")
        return first, second

    first, second = asyncio.run(calls())
    assert (first.reused, first.embedded) == (5, 1)
    assert (second.reused, second.embedded) == (0, 1)


def test_the_writes_addresses_are_read_first_and_what_they_answer_is_not_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts = _texts(40)
    lookups = _Lookups(_stored_of(texts[:30]))
    embedder, got = _reusing(
        monkeypatch, lookups, texts, source_uris=[URI, "doc://handbook/a.md", URI]
    )
    first, probe = lookups.calls
    assert first["at"] == sorted({URI, "doc://handbook/a.md"})
    assert first["shas"] == sorted({embed_input_digest(t) for t in texts})
    # The ten the addresses did not answer, namespace-wide.
    assert probe["at"] is None
    assert probe["shas"] == sorted(embed_input_digest(t) for t in texts[30:])
    assert embedder.calls == [texts[30:]] and got.reused == 30


@pytest.mark.parametrize(("missing", "probed"), [(PROBE_MAX, True), (PROBE_MAX + 1, False)])
def test_a_few_missing_inputs_are_probed_namespace_wide_and_more_are_embedded(
    monkeypatch: pytest.MonkeyPatch, missing: int, probed: bool
) -> None:
    texts = _texts(20 + missing)
    lookups = _Lookups(_stored_of(texts[:20]))
    embedder, got = _reusing(monkeypatch, lookups, texts)
    probes = [c for c in lookups.calls if c["at"] is None]
    if probed:
        assert [p["shas"] for p in probes] == [sorted(embed_input_digest(t) for t in texts[20:])]
    else:
        assert probes == []
    assert embedder.calls == [texts[20:]] and got.reused == 20


def test_a_text_moved_from_another_address_is_found_by_the_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A new address holds no chunk: the write lists none, and the probe finds the text.
    texts = _texts(3)
    lookups = _Lookups(_stored_of(texts))
    embedder, got = _reusing(monkeypatch, lookups, texts, source_uris=[])
    assert [c["at"] for c in lookups.calls] == [None]
    assert embedder.calls == [] and got.reused == 3


def test_a_new_batch_of_many_inputs_makes_no_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = _texts(PROBE_MAX + 1)
    lookups = _Lookups({})
    embedder, got = _reusing(monkeypatch, lookups, texts, source_uris=[])
    assert lookups.calls == []
    assert embedder.calls == [texts] and got.embedded == len(texts)


@pytest.mark.parametrize("fails_at", [0, 1])
def test_a_failed_lookup_embeds_what_it_did_not_find(
    monkeypatch: pytest.MonkeyPatch,
    counted: dict[str, _Counter],
    caplog: pytest.LogCaptureFixture,
    fails_at: int,
) -> None:
    # The by-address read fails (0), or the probe after it (1), which keeps its hits.
    texts = _texts(8)
    lookups = _Lookups(_stored_of(texts[:5]), fail=fails_at)
    with caplog.at_level(logging.WARNING, logger=vector_reuse.__name__):
        embedder, got = _reusing(monkeypatch, lookups, texts)
    kept = texts[:5] if fails_at else []
    assert embedder.calls == [[t for t in texts if t not in kept]]
    assert got.reused == len(kept)
    assert got.vectors == [unit_vector(t, 8) for t in texts]
    outcomes = {a["outcome"]: n for n, a in counted["reuse"].added}
    assert outcomes == ({"hit": 5, "lookup_failed": 3} if fails_at else {"lookup_failed": 8})
    (record,) = caplog.records
    assert record.getMessage() == (
        "vector reuse lookup failed on upsert (ConnectionError); embedding the rest"
    )


def test_a_failed_lookup_logs_the_clickhouse_code_and_no_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    timeout = DatabaseError("Code: 159. DB::Exception: Timeout exceeded: doc://secret.md")
    with caplog.at_level(logging.WARNING, logger=vector_reuse.__name__):
        _reusing(monkeypatch, _Lookups({}, fail=0, error=timeout), _texts(2))
    (record,) = caplog.records
    assert record.getMessage() == (
        "vector reuse lookup failed on upsert (DatabaseError code 159); embedding the rest"
    )


def test_a_writer_that_must_embed_again_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    texts = _texts(3)
    lookups = _Lookups(_stored_of(texts))
    embedder, got = _reusing(monkeypatch, lookups, texts, reuse=False)
    assert lookups.calls == []
    assert embedder.calls == [texts] and got.reused == 0
    assert counted["reuse"].added == [] and counted["saved"].added == []


def test_the_lookup_is_keyed_by_the_embedders_own_model_and_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A label over the served model stores its rows under the label, never the served name.
    base = TokenEmbedder(dim=4)
    base.model_name = "text-embedding-3-large"
    alias = AliasEmbedder(base=base, spec="ctx:text-embedding-3-large")  # type: ignore[arg-type]
    lookups = _Lookups({})
    _reusing(monkeypatch, lookups, _texts(2), embedder=alias)
    assert {c["model"] for c in lookups.calls} == {("ctx:text-embedding-3-large", 4)}
    assert {c["scope"] for c in lookups.calls} == {(ORG, NS)}


def test_an_empty_call_reads_and_embeds_nothing(
    monkeypatch: pytest.MonkeyPatch, counted: dict[str, _Counter]
) -> None:
    lookups = _Lookups({})
    embedder, got = _reusing(monkeypatch, lookups, [])
    assert (lookups.calls, embedder.calls, got) == ([], [], vector_reuse.Embedded([], 0, 0))
    assert counted["reuse"].added == []


def test_a_batch_over_many_addresses_is_read_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2,500 digests over 500 addresses: no list is bound as a parameter, so none is cut.
    ch = RecordingCH(strict=False)
    monkeypatch.setattr(chunks_repo, "_default_client", lambda: ch)
    uris = [f"doc://handbook/{i:03d}.md" for i in range(500)]
    texts = _texts(2500)
    embedder = TokenEmbedder()
    asyncio.run(embed_reusing(ORG, NS, embedder, texts, source_uris=uris, path="bulk_add"))
    (statement,) = ch.calls
    assert statement.external_data is not None
    assert embedder.calls == [texts]


def test_the_digest_is_the_one_a_stored_chunk_row_carries() -> None:
    # Rows an older build wrote are reused by this one, and the other way round: a change of
    # the digest fails here.
    context, text = "Handbook › Returns", "Refunds are issued within 14 days."
    row = chunks_repo.build_chunk_rows(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        title="Handbook",
        chunks=[Chunk(0, text, context=context)],
        contexts=[context],
        embeddings=[[0.0] * 8],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="markdown",
        embedding_model="token-test-embedder",
        embedding_dim=8,
        now=datetime(2026, 1, 1),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "imported"},
    )
    assert row[0]["embed_input_sha256"] == embed_input_digest(embedding_text(context, text))
    assert embed_input_digest("Refunds are issued within 14 days.") == (
        "ff07d2ea9d568b03e9728035735fad8055ac401f27b10dd57a02217c46028ca4"
    )
