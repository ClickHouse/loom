"""`embeddings.live_vectors` and `published_vectors`, a semantic admission's gap measure,
and `vector_models`, memory.get's `embedding_models`, against the production
`loom.memory_embeddings` on clickhouse-local."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = ["SET enable_quantized_codec = 1", ddl("memory_embeddings"), *setup]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return run(self.setup, sql, params)


def _row(
    key: str,
    model: str,
    value: float,
    *,
    version: int = 1,
    deleted: bool = False,
    sha: str = "",
    dim: int = 3072,
    scope: str = "private",
    cues: tuple[str, ...] = (),
) -> str:
    """A published document's row; `dim` 0 makes it the stub that queues the key for the
    embedding worker."""
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding_model, version, "
        "embedding_dim, embedding, memory_key_embedding, tombstoned_at, content_sha256, applies_when) VALUES "
        f"('o', 'n', 'a', 'u1', '-', '{key}', 'fact', '{scope}', 'x', '{model}', {version}, "
        f"{dim}, arrayWithConstant(3072, toBFloat16({value})), "
        f"arrayWithConstant(3072, toBFloat16(0)), {'now()' if deleted else 'NULL'}, '{sha}', {list(cues)})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_gap_is_measured_by_one_models_vectors() -> None:
    """A key keeps a live row per model, each in its own space: only the asked model's
    vector is read, and a key with none under it reads as missing."""
    from server.memory.store import embeddings

    ch = _LocalCH(_row("k1", "m1", 1), _row("k1", "m2", 2), _row("k2", "m2", 3))
    got = await embeddings.live_vectors(
        "o",
        "n",
        [("a", "u1", "-", "k1"), ("a", "u1", "-", "k2")],
        model="m1",
        ch=ch,  # type: ignore[arg-type]
    )
    assert list(got) == [("a", "u1", "-", "k1")]
    assert set(got[("a", "u1", "-", "k1")]) == {1.0}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_gap_row_is_measured_by_its_newest_version_and_a_deleted_one_by_none() -> None:
    """A key is measured by its newest live row of the model; a key whose newest row is a
    tombstone reads as missing, though an older row is live."""
    from server.memory.store import embeddings

    ch = _LocalCH(
        _row("k1", "m1", 1),
        _row("k1", "m1", 4, version=2),
        _row("k2", "m1", 5),
        _row("k2", "m1", 6, version=2, deleted=True),
    )
    got = await embeddings.live_vectors(
        "o",
        "n",
        [("a", "u1", "-", "k1"), ("a", "u1", "-", "k2")],
        model="m1",
        ch=ch,  # type: ignore[arg-type]
    )
    assert {key: set(vector) for key, vector in got.items()} == {("a", "u1", "-", "k1"): {4.0}}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_published_vector_measures_only_a_revision_of_its_own_text() -> None:
    """A key's live vector measures a revision only when both carry the same real content
    hash. A live vector of another text, a stub of the revision's own (no vector of its text
    yet) and no live row (a key deleted since, or never held) read as empty, so the revision
    is no peer, whatever the hashes. A placeholder hash on either side of a live vector reads
    as None: nothing to measure."""
    from server.memory.store import embeddings

    a, b = "a" * 64, "b" * 64
    ch = _LocalCH(
        _row("k1", "m1", 1, sha=a),
        _row("k2", "m1", 2),  # stored before hashes
        _row("k3", "m1", 0, sha=a, dim=0),
        _row("k5", "m1", 5, sha=a, deleted=True),
    )

    def revision(key: str, sha: str) -> dict[str, str]:
        return {
            "agent": "a",
            "user_id": "u1",
            "session_id": "-",
            "memory_key": key,
            "content_sha256": sha,
        }

    got = await embeddings.published_vectors(
        "o",
        "n",
        [
            revision("k1", a),
            {**revision("k1", a), "applies_when": ["other symptom"]},
            revision("k1", b),
            revision("k1", ""),
            revision("k2", a),
            revision("k3", a),
            revision("k3", ""),
            revision("k4", a),
            revision("k4", ""),
            revision("k4", "0"),
            revision("k5", a),
        ],
        model="m1",
        ch=ch,  # type: ignore[arg-type]
    )
    assert [None if v is None else set(v) for v in got] == [
        {1.0},
        set(),
        set(),
        None,
        None,
        set(),
        set(),
        set(),
        set(),
        set(),
        set(),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_keys_vector_models_are_those_holding_a_vector_of_its_text() -> None:
    """Fails when memory.get's `embedding_models` names a model whose vector is not of the
    row's text, or leaves out one whose vector search serves: each model counts by the
    key's newest live row of it, with a vector and the text's hash or none (a row stored
    before hashes, which search serves too), in the key's own scope."""
    from server.memory.store import embeddings

    a, b = "a" * 64, "b" * 64
    ch = _LocalCH(
        _row("k1", "m2", 1, sha=a),
        _row("k1", "m1", 1, sha=a),
        _row("k1", "m3", 1, sha=b),  # a vector of another text
        _row("k1", "m4", 0, sha=a, dim=0),  # a stub waiting for its vector
        _row("k1", "m5", 1, sha=a, deleted=True),
        _row("k1", "m6", 1, sha=a),
        _row("k1", "m6", 0, sha=a, dim=0, version=2),  # its newest row is a stub
        _row("k1", "m7", 1, sha=a, scope="shared"),  # a promoted copy's
        _row("k2", "m8", 1, sha=a),  # another key's
        _row("k1", "m9", 1),  # stored before hashes
    )
    ident = ("a", "u1", "-", "k1")
    got = await embeddings.vector_models("o", "n", ident, a, [], ch=ch)  # type: ignore[arg-type]
    assert got == ["m1", "m2", "m9"]
    assert await embeddings.vector_models("o", "n", ident, b, [], ch=ch) == ["m3", "m9"]  # type: ignore[arg-type]
    assert await embeddings.vector_models("o", "n", ident, "", [], ch=ch) == []  # type: ignore[arg-type]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_model_switch_and_a_cue_edit_leave_only_the_current_model() -> None:
    """The two models embedded the same answer with different ordered cues."""
    from server.memory.store import embeddings

    sha = "a" * 64
    ch = _LocalCH(
        _row("k1", "m1", 1, sha=sha, cues=("billing", "refund")),
        _row("k1", "m2", 1, sha=sha, cues=("shipping",)),
    )
    ident = ("a", "u1", "-", "k1")

    async def models(cues: list[str]) -> list[str]:
        return await embeddings.vector_models("o", "n", ident, sha, cues, ch=ch)  # type: ignore[arg-type]

    assert await models(["shipping"]) == ["m2"]
    assert await models(["billing", "refund"]) == ["m1"]
    assert await models(["refund", "billing"]) == []
    assert await models([]) == []
