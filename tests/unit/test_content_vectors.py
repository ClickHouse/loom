"""Content namespaces' vectors of record (docs/architecture/content-shards.md#vectors-of-record):
the int8 form and its dot product against a numpy reference, the sign code and the 4-bit
query's code score, the `vectors` row and its input digest, the reuse of an unchanged
chunk's vector, `content_embedding_model`'s resolution, and the query a memory-and-document
search embeds once. CH-free; tests/integration/test_content_vectors_shard.py runs the reuse
read and a model switch's deletes on a shard."""

from __future__ import annotations

import os
from typing import Any

import numpy as np
import pytest

from server.core.errors import ProviderUnavailableError
from server.core.vectors.prefix import project
from server.embedding import content as content_embedding
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.prefix import PrefixEmbedder
from server.knowledge.app import content_vectors as reuse_app
from server.knowledge.app.content_vectors import NewChunk, Version
from server.knowledge.domain import content_vectors as cv
from server.knowledge.domain.content_seal import DocumentKey, input_digest
from server.knowledge.store import content_vectors as store
from server.llm.embedding_route import Reads
from server.settings import settings

# A search's reads: one standard namespace, which no route of these tests serves.
READS = Reads.of("acme", ("default",))

RNG = np.random.default_rng(7)
DOC = bytes(range(16))


def _unit(n: int, dims: int = 1024) -> np.ndarray:
    x = RNG.standard_normal((n, dims)).astype(np.float32)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def _key() -> DocumentKey:
    return DocumentKey(os.urandom(32))


# -- the int8 vector and its dot product -----------------------------------------------------


def test_int8_of_and_dot_match_a_numpy_reference_within_the_quantisation_bound() -> None:
    docs, query = _unit(200), _unit(1)[0]
    stored = [cv.int8_of(d) for d in docs]
    for d, s in zip(docs, stored, strict=True):
        assert s.values.dtype == np.int8 and np.abs(s.values).max() == cv.INT8_LEVELS
        assert np.float32(s.scale) == np.float32(np.abs(d).max() / 127)
        # Each coordinate is within half a step of its float.
        assert np.abs(s.values * np.float32(s.scale) - d).max() <= s.scale / 2 + 1e-7
    values = np.stack([s.values for s in stored])
    scales = np.array([s.scale for s in stored], dtype=np.float32)
    scores = cv.dot(query, values, scales)
    exact = docs @ query
    # |q · e| ≤ |q|₁ · step/2 for the rounding error e of each row.
    assert np.all(np.abs(scores - exact) <= np.abs(query).sum() * scales / 2 + 1e-5)
    assert cv.exact_int8_top_k(query, values, scales, 5) == list(np.argsort(-scores)[:5])


def test_the_vector_of_record_is_the_int8_form_of_the_renormalised_prefix() -> None:
    full = _unit(1, 3072)[0].tolist()
    head = project(full, 1024)
    stored = cv.int8_of(head)
    assert stored.values.shape == (1024,)
    assert np.array_equal(stored.values, cv.int8_of(np.asarray(head, np.float32)).values)
    assert np.isclose(np.linalg.norm(stored.values * stored.scale), 1.0, atol=1e-2)


def test_a_zero_vector_keeps_a_zero_scale() -> None:
    zero = cv.int8_of([0.0] * 8)
    assert zero.scale == 0.0 and not zero.values.any()


# -- the sign code and the 4-bit query -------------------------------------------------------


def test_the_sign_code_sets_a_bit_exactly_where_the_int8_value_is_above_zero() -> None:
    for dims in (1024, 1536, 100):
        values = cv.int8_of(_unit(1, dims)[0]).values
        values[:3] = 0  # zero is not above 0
        code = cv.sign_code(values)
        assert len(code) == -(-dims // 64) and all(0 <= w < 1 << 64 for w in code)
        bits = [(code[i // 64] >> (i % 64)) & 1 for i in range(dims)]
        assert bits == [int(v > 0) for v in values]
        assert sum(w.bit_count() for w in code) == int((values > 0).sum())


def test_a_code_recomputed_from_a_stored_row_equals_the_writers() -> None:
    vector = cv.int8_of(_unit(1)[0])
    row = store.vector_row(
        7,
        11,
        DOC,
        5,
        0,
        "m",
        vector.values.tolist(),
        vector.scale,
        b"\0" * 32,
        hidden=False,
        hidden_passage=0,
    )
    read_back = np.asarray(row["vector"], dtype=np.int8)
    assert cv.sign_code(read_back) == cv.sign_code(vector.values)


def test_query_levels_are_integers_in_minus_7_to_7_with_the_largest_magnitude_at_7() -> None:
    for query in _unit(20):
        words = cv.query_levels(query)
        assert words.levels.min() >= -7 and words.levels.max() <= 7
        assert np.abs(words.levels).max() == 7
        top = int(np.argmax(np.abs(query)))
        assert abs(int(words.levels[top])) == 7
        assert np.array_equal(words.levels, np.rint(query / np.abs(query).max() * 7))


def test_the_code_score_is_the_levels_dot_the_set_bits_and_ranks_as_q4_dot_sign() -> None:
    docs, queries = _unit(300), _unit(10)
    codes = np.array([cv.sign_code(cv.int8_of(d).values) for d in docs], dtype=np.uint64)
    bits = np.array([cv.int8_of(d).values > 0 for d in docs], dtype=np.int64)
    for query in queries:
        words = cv.query_levels(query)
        levels = words.levels.astype(np.int64)
        expected = bits @ levels
        assert cv.code_scores(codes, words).tolist() == expected.tolist()
        # One code alone, as the vector leg's SQL scores a row, gives the same score.
        assert cv.code_scores(codes[:1], words).tolist() == expected[:1].tolist()
        # Affine in the 4-bit query's dot product with sign(x): 2·score − Σ levels.
        signs = 2 * bits - 1
        assert (signs @ levels).tolist() == (2 * expected - levels.sum()).tolist()


# -- the `vectors` row and its digest --------------------------------------------------------


def test_a_vectors_row_holds_plain_columns_and_its_chunks_hidden_flag_and_passage() -> None:
    vector = cv.int8_of(_unit(1)[0])
    digest = input_digest(_key(), "a window")
    row = store.vector_row(
        7,
        11,
        DOC,
        5,
        3,
        "m",
        vector.values.tolist(),
        vector.scale,
        digest,
        hidden=True,
        hidden_passage=99,
    )
    assert row == {
        "org_id": 7,
        "ns_id": 11,
        "doc_key": DOC,
        "content_version": 5,
        "chunk": 3,
        "model": "m",
        "vector": vector.values.tolist(),
        "scale": vector.scale,
        "input_hmac": digest,
        "hidden": 1,
        "hidden_passage": 99,
    }
    assert not [c for c in row if c.endswith("_enc") or c == "enc"]


def test_the_digest_is_an_hmac_under_the_versions_document_key() -> None:
    one, two = _key(), _key()
    assert input_digest(one, "same text") != input_digest(two, "same text")
    assert input_digest(one, "same text") == input_digest(one, "same text")
    assert len(input_digest(one, "same text")) == 32
    import hashlib

    plain = hashlib.sha256(b"same text").digest()
    assert plain not in (input_digest(one, "same text"), input_digest(two, "same text"))
    with pytest.raises(TypeError):
        input_digest(one.secret, "same text")  # type: ignore[arg-type]


# -- reuse -----------------------------------------------------------------------------------


class _Shard:
    """A shard's `vectors` rows of one version, read as the reuse read reads them."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append((sql, params))
        return [
            r
            for r in self.rows
            if (r["content_version"], r["doc_key"], r["model"])
            == (params["content_version"], params["doc_key"], params["model"])
        ]


async def test_reuse_keeps_an_unchanged_chunks_vector_with_its_digest_under_the_new_key() -> None:
    live, new = Version(5, _key()), Version(9, _key())
    kept, edited = cv.int8_of(_unit(1)[0]), cv.int8_of(_unit(1)[0])

    def stored(chunk: int, vector: cv.Int8Vector, text: str, doc: bytes = DOC) -> dict[str, Any]:
        digest = input_digest(live.key, text).hex().upper()
        return {
            "chunk": chunk,
            "vector": vector.values.tolist(),
            "scale": vector.scale,
            "input_hmac": digest,
            "content_version": 5,
            "doc_key": doc,
            "model": "m",
        }

    other_doc = bytes(16)
    shard = _Shard(
        [stored(0, kept, "kept"), stored(1, edited, "old"), stored(0, edited, "new", other_doc)]
    )
    chunks = [NewChunk(0, "new"), NewChunk(1, "kept", hidden=True, hidden_passage=4)]
    rows = await reuse_app.reuse(
        shard,  # type: ignore[arg-type]
        7,
        11,
        DOC,
        "m",
        live=live,
        new=new,
        chunks=chunks,
    )
    # "new" is another document's input: no row of it is read, so it is embedded.
    assert rows[0] is None
    assert rows[1] == store.vector_row(
        7,
        11,
        DOC,
        9,
        1,
        "m",
        kept.values.tolist(),
        kept.scale,
        input_digest(new.key, "kept"),
        hidden=True,
        hidden_passage=4,
    )
    [(sql, params)] = shard.reads
    assert "WHERE content_version = {content_version:UInt64} AND org_id" in sql
    assert params == {"org_id": 7, "ns_id": 11, "model": "m", "doc_key": DOC, "content_version": 5}


async def test_a_document_with_no_live_version_reads_nothing() -> None:
    shard = _Shard([])
    rows = await reuse_app.reuse(
        shard,  # type: ignore[arg-type]
        7,
        11,
        DOC,
        "m",
        live=None,
        new=Version(9, _key()),
        chunks=[NewChunk(0, "x")],
    )
    assert rows == [None] and shard.reads == []


# -- content_embedding_model -----------------------------------------------------------------


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "content_embedding_model", "")
    return monkeypatch


def test_an_empty_content_model_is_the_1024_prefix_of_the_embedding_model(
    provider: pytest.MonkeyPatch,
) -> None:
    assert settings.content_model() == "prefix:1024:text-embedding-3-large"
    provider.setattr(settings, "content_embedding_model", "prefix:1536:text-embedding-3-large")
    assert settings.content_model() == "prefix:1536:text-embedding-3-large"


@pytest.mark.parametrize(("dim", "label"), [(384, "prefix:384:m"), (1024, "prefix:1024:m")])
def test_an_empty_content_model_of_a_narrower_model_is_its_own_width(
    provider: pytest.MonkeyPatch, dim: int, label: str
) -> None:
    provider.setattr(settings, "embedding_model", "m")
    provider.setattr(settings, "embedding_dim", dim)
    assert settings.content_model() == label
    assert settings.content_model_refusal(label) is None


@pytest.mark.parametrize(
    ("named", "dim", "refusal"),
    [
        ("prefix:4096:text-embedding-3-large", 3072, "wider than"),
        ("prefix:1024:text-embedding-3-large", 768, "wider than"),
        ("prefix:1024:text-embedding-3-small", 3072, "prefix:<dims>:text-embedding-3-large"),
        ("text-embedding-3-small", 3072, "prefix:<dims>:text-embedding-3-large"),
    ],
)
def test_a_content_model_wider_than_the_model_or_of_another_model_is_refused(
    provider: pytest.MonkeyPatch, named: str, dim: int, refusal: str
) -> None:
    provider.setattr(settings, "content_embedding_model", named)
    provider.setattr(settings, "embedding_dim", dim)
    with pytest.raises(ValueError, match=refusal):
        settings.content_model()
    assert refusal in str(settings.content_model_refusal(named))


def test_the_content_model_of_the_fake_embedder_cuts_the_label_it_stores(
    provider: pytest.MonkeyPatch,
) -> None:
    """The fake embedder stores its vectors as `fake-ngram-<embedding_dim>` whatever
    `embedding_model` says, so the content model names that label, and the prefix embedder
    over it takes the model a placement and a boot accept and refuses the one they
    refuse."""
    provider.setattr(settings, "embedding_model", "fake-ngram-1024")
    served = FakeNGramEmbedder(dim=3072)
    assert served.model_name == "fake-ngram-3072"
    assert settings.content_model() == "prefix:1024:fake-ngram-3072"
    assert PrefixEmbedder(base=served, spec=settings.content_model()).dim == 1024
    assert settings.content_model_refusal("prefix:1024:fake-ngram-1024") is not None
    with pytest.raises(ValueError):
        PrefixEmbedder(base=served, spec="prefix:1024:fake-ngram-1024")


def test_the_content_model_of_a_local_model_named_otherwise_cuts_local(
    provider: pytest.MonkeyPatch,
) -> None:
    provider.setattr(settings, "embedding_provider", "local")
    provider.setattr(settings, "embedding_model", "bge-small")
    provider.setattr(settings, "embedding_dim", 384)
    assert settings.content_model() == "prefix:384:local"
    assert settings.content_model_refusal("prefix:384:bge-small") is not None


def test_the_content_model_is_not_a_live_setting() -> None:
    from server.settings import Settings
    from server.settings._live import is_live

    assert not is_live(Settings.model_fields["content_embedding_model"])


# -- the query of a memory-and-document search -----------------------------------------------


class _Counting(FakeNGramEmbedder):
    def __init__(self) -> None:
        super().__init__(dim=3072)
        self.calls = 0

    async def embed(self, text: str) -> list[float]:
        self.calls += 1
        return await super().embed(text)


async def test_a_memory_and_document_search_embeds_once_and_cuts_the_document_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = _Counting()
    monkeypatch.setattr(content_embedding, "get_embedder", lambda: served)
    serving = f"prefix:1024:{served.model_name}"
    memories, documents = await content_embedding.query_vectors(
        "who owns billing", serving, reads=READS
    )
    assert served.calls == 1
    assert len(memories) == 3072 and len(documents) == 1024
    assert documents == project(memories, 1024)
    assert content_embedding.content_embedder(serving).model_name == serving


async def test_a_search_embeds_with_the_namespaces_serving_model_not_the_configured_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While a namespace switches from 1,024 to 1,536 dims its searches read the 1,024
    space, so the document query is cut at the serving model's width."""
    served = _Counting()
    monkeypatch.setattr(content_embedding, "get_embedder", lambda: served)
    monkeypatch.setattr(settings, "content_embedding_model", f"prefix:1536:{served.model_name}")
    serving = f"prefix:1024:{served.model_name}"
    memories, documents = await content_embedding.query_vectors(
        "who owns billing", serving, reads=READS
    )
    assert len(documents) == 1024 and documents == project(memories, 1024)


@pytest.mark.parametrize("model", ["prefix:1024:text-embedding-3-large", "prefix:4096:{served}"])
async def test_a_model_the_served_embedder_cannot_cut_loses_only_the_documents_vector(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    """A namespace still serving a model this process cannot embed with, until its switch
    flips: the query keeps its memories vector and has no documents vector."""
    served = _Counting()
    monkeypatch.setattr(content_embedding, "get_embedder", lambda: served)
    label = model.format(served=served.model_name)
    with pytest.raises(ProviderUnavailableError, match="cannot embed"):
        content_embedding.content_embedder(label)
    memories, documents = await content_embedding.query_vectors("who", label, reads=READS)
    assert len(memories) == 3072 and documents is None and served.calls == 1
