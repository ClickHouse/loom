"""The row a pooled memory.set chunk was cut from, read on clickhouse-local against the
real `loom.memory_embeddings` and `loom.memory`: the writer's served row, in the namespace
the chunk is stored in, whose current value cuts that chunk."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from server.core import naming
from server.core.ch_params import FIELD_BYTES, chunks
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.memory.app.retrieval import pool
from server.memory.app.retrieval.pool import (
    ChunkId,
    SetChunkRow,
    _set_chunk_rows,
    fold_set_chunks,
    read_set_rows,
)
from server.memory.app.set_chunks import plan_set_chunks, set_chunk_identities
from server.memory.domain.search_types import SearchHit, SearchQuery
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, VECTOR, LocalCH, ddl
from tests.unit.test_memory_search_service import _q

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

LONG_V1 = "The replica lagged after the merge storm. " * 80
LONG_V2 = "The tier was resized and the lag cleared. " * 80
# An edit of LONG_V1 that keeps its first four chunks and changes its last.
EDITED_V1 = LONG_V1 + "The kept copy adds a closing line of its own."


def _row(
    user: str,
    session: str,
    version: int,
    value: str,
    *,
    status: str = "active",
    valid_to: str = "NULL",
    model: str = "text-embedding-3-small",
    tags: str = "[]",
    memory_type: str = "semantic",
    source_class: str = "",
    verified: int = 0,
    namespace: str = "ns",
    label_set: int = 0,
) -> list[str]:
    """A row's vector at `version`, of `source_class` and attested when `verified`, and its
    stored value, in `namespace` under `label_set`."""
    return [
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding, "
        "embedding_model, embedding_dim, version, status, valid_to, tags, source_class, "
        "verified, label_set_id) VALUES "
        f"('clickhouse', '{namespace}', 'bot', '{user}', '{session}', 'lesson_a', "
        f"'{memory_type}', 'private', 't', {VECTOR}, {VECTOR}, '{model}', 3072, {version}, "
        f"'{status}', {valid_to}, {tags}, '{source_class}', {verified}, {label_set})",
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, status, label_set_id) VALUES ('clickhouse', "
        f"'{namespace}', 'bot', '{user}', '{session}', 'lesson_a', '{memory_type}', '{value}', "
        f"{version}, '{status}', {label_set})",
    ]


def _local_ch(*rows: list[str]) -> LocalCH:
    return LocalCH(*EMBEDDINGS, ddl("memory"), *(statement for row in rows for statement in row))


def _chunk(user: str, value: Any, index: int = 0, namespace: str = "ns") -> SearchHit:
    """The pooled hit of `value`'s chunk `index`, as the chunk leg builds it, stored in
    `namespace`."""
    passage = plan_set_chunks(value, "semantic", "lesson_a")[0][index][0]
    (sha,) = {s for i, s in set_chunk_identities(value, "semantic", "lesson_a") if i == index}
    return SearchHit(
        memory_key=f"chunk:memory.set:lesson_a:{index}",
        memory_type="episodic",
        content_excerpt=passage,
        distance=0.2,
        source="chunk",
        parent_memory_key="lesson_a",
        identity=("bot", user, "memory.set:lesson_a"),
        row_namespace=namespace,
        chunk_sha256=sha,
    )


def _named(chunk: SearchHit, session: str, version: int, value: Any) -> dict[Any, SetChunkRow]:
    key = ChunkId("bot", "u", "lesson_a", 0, chunk.chunk_sha256, "ns")
    return {
        key: SetChunkRow(
            ("bot", "u", session), version, (), "", False, sha256_value(value), "semantic"
        )
    }


@pytest.mark.asyncio
async def test_a_chunk_names_the_row_whose_value_cuts_it() -> None:
    ch = _local_ch(_row("u", "s1", 1, LONG_V1), _row("u", "s2", 2, LONG_V2))
    chunk = _chunk("u", LONG_V1)
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s1", 1, LONG_V1)


@pytest.mark.asyncio
async def test_a_chunk_no_rows_value_cuts_any_more_names_none() -> None:
    # s1 was re-set short after its long value was chunked: the chunk is stale
    ch = _local_ch(_row("u", "s1", 3, "a short value now"), _row("u", "s0", 1, LONG_V2))
    assert await _set_chunk_rows(ch, _q(), [_chunk("u", LONG_V1)]) == {}


@pytest.mark.asyncio
async def test_two_rows_holding_one_value_give_the_chunk_to_the_newest() -> None:
    ch = _local_ch(_row("u", "s1", 1, LONG_V1), _row("u", "s2", 5, LONG_V1))
    chunk = _chunk("u", LONG_V1)
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s2", 5, LONG_V1)


@pytest.mark.asyncio
async def test_two_rows_at_one_version_give_the_chunk_to_one_of_them_always() -> None:
    ch = _local_ch(_row("u", "s2", 4, LONG_V1), _row("u", "s1", 4, LONG_V1))
    chunk = _chunk("u", LONG_V1)
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s1", 4, LONG_V1)


@pytest.mark.asyncio
async def test_a_newer_duplicate_of_the_value_leaves_the_chunk_to_the_served_row() -> None:
    ch = _local_ch(_row("u", "s1", 1, LONG_V1), _row("u", "s2", 5, LONG_V1, status="duplicate"))
    chunk = _chunk("u", LONG_V1)
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s1", 1, LONG_V1)


@pytest.mark.asyncio
async def test_a_row_the_fact_leg_does_not_serve_names_none() -> None:
    ch = _local_ch(_row("u", "s1", 1, LONG_V1, valid_to="'2001-01-01 00:00:00'"))
    assert await _set_chunk_rows(ch, _q(), [_chunk("u", LONG_V1)]) == {}


@pytest.mark.asyncio
async def test_a_row_embedded_under_another_model_still_names_its_chunks() -> None:
    # the vector checks rank a row; they do not decide whether it is served
    ch = _local_ch(_row("u", "s1", 1, LONG_V1, model="an-older-model"))
    chunk = _chunk("u", LONG_V1)
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s1", 1, LONG_V1)


@pytest.mark.asyncio
async def test_a_row_outside_the_hard_tags_is_not_served() -> None:
    ch = _local_ch(_row("u", "s1", 1, LONG_V1))
    assert await _set_chunk_rows(ch, _q(tags=["kind:lesson"]), [_chunk("u", LONG_V1)]) == {}


@pytest.mark.asyncio
async def test_a_row_inside_the_hard_tags_names_its_chunk_with_its_tags() -> None:
    # the hit made from the chunk is stamped with them, so the tag belt judges its own row
    ch = _local_ch(_row("u", "s1", 1, LONG_V1, tags="['kind:lesson', 'x']"))
    chunk = _chunk("u", LONG_V1)
    (named,) = (await _set_chunk_rows(ch, _q(tags=["kind:lesson"]), [chunk])).values()
    assert named == SetChunkRow(
        ("bot", "u", "s1"),
        1,
        ("kind:lesson", "x"),
        "",
        False,
        sha256_value(LONG_V1),
        "semantic",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("older", "newer"),
    [(("asserted", 0), ("external", 1)), (("external", 1), ("imported", 0))],
    ids=["attested_now", "attested_before"],
)
async def test_a_chunk_names_its_rows_class_and_attestation_at_the_version_it_was_cut_from(
    older: tuple[str, int], newer: tuple[str, int]
) -> None:
    # the hit made from the chunk names both: the fence reads its text by its row's class,
    # and memory.ask holds an unattested `external` row out of its answer
    ch = _local_ch(
        _row("u", "s1", 1, LONG_V1, source_class=older[0], verified=older[1]),
        _row("u", "s1", 2, LONG_V1, source_class=newer[0], verified=newer[1]),
    )
    chunk = _chunk("u", LONG_V1)
    (named,) = (await _set_chunk_rows(ch, _q(), [chunk])).values()
    assert named == SetChunkRow(
        ("bot", "u", "s1"),
        2,
        (),
        newer[0],
        bool(newer[1]),
        sha256_value(LONG_V1),
        "semantic",
    )


@pytest.mark.asyncio
async def test_only_the_writers_newest_rows_of_the_key_are_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_set_chunk_rows", 1)
    ch = _local_ch(
        *[_row("u", f"s{i}", i, LONG_V2) for i in range(1, 6)], _row("u", "s9", 9, LONG_V1)
    )
    chunk = _chunk("u", LONG_V1)
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s9", 9, LONG_V1)
    # a value only rows past the bound hold names no row
    assert await _set_chunk_rows(ch, _q(), [_chunk("u", LONG_V2)]) == {}
    monkeypatch.setattr(settings, "memory_search_set_chunk_rows", 64)
    older = _chunk("u", LONG_V2)
    assert await _set_chunk_rows(ch, _q(), [older]) == _named(older, "s5", 5, LONG_V2)


@pytest.mark.asyncio
@pytest.mark.parametrize(("category", "named"), [("runbooks", True), ("other", False)])
async def test_a_hard_category_decides_whether_the_row_is_served(
    category: str, named: bool
) -> None:
    # the hard category filter is a subquery inside the HAVING argMax
    ch = _local_ch(
        _row("u", "s1", 1, LONG_V1),
        [
            ddl("categories"),
            ddl("memory_categories"),
            "INSERT INTO loom.categories (org, namespace, category_id, name, embedding) VALUES "
            f"('clickhouse', 'ns', 'c1', 'runbooks', {VECTOR}), ('clickhouse', 'ns', 'c2', 'other', {VECTOR})",
            "INSERT INTO loom.memory_categories (org, namespace, memory_key, category_id) "
            "VALUES ('clickhouse', 'ns', 'lesson_a', 'c1')",
        ],
    )
    chunk = _chunk("u", LONG_V1)
    rows = await _set_chunk_rows(ch, _q(category=category), [chunk])
    assert rows == (_named(chunk, "s1", 1, LONG_V1) if named else {})


@pytest.mark.asyncio
async def test_the_writer_keys_fit_one_form_field() -> None:
    # a chunk of a writer and key past the field names no row and drops
    asked: list[dict[str, Any]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            asked.append(params)
            return []

    base = _chunk("u", LONG_V1)
    keys = [f"{'k' * 200}{i:04d}" for i in range(1000)]
    pooled = [
        replace(base, parent_memory_key=k, memory_key=f"chunk:memory.set:{k}:0") for k in keys
    ]
    assert await _set_chunk_rows(_CH(), _q(), pooled) == {}
    bound = asked[0]["set_rows"]
    every = sorted(("bot", "u", k) for k in keys)
    assert 0 < len(bound) < len(every) and bound == every[: len(bound)]
    assert next(chunks(bound, limit=FIELD_BYTES)) == bound


@pytest.mark.asyncio
async def test_rows_holding_one_value_chunk_it_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # a key written in three sessions with one value: each row read, the value chunked once
    calls: list[str] = []
    real = pool.set_chunk_identities

    def counting(value: Any, memory_type: str, memory_key: str) -> Any:
        calls.append(memory_type)
        return real(value, memory_type, memory_key)

    monkeypatch.setattr(pool, "set_chunk_identities", counting)
    ch = _local_ch(*(_row("u", s, v, LONG_V1) for s, v in (("s1", 1), ("s2", 2), ("s3", 3))))
    chunk = _chunk("u", LONG_V1)
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s3", 3, LONG_V1)
    assert calls == ["semantic"]


@pytest.mark.asyncio
async def test_one_text_under_two_types_is_cut_by_each_type() -> None:
    # a procedure chunks from its steps, any other type from its JSON: the newer procedural
    # row does not cut the chunk the older semantic row's text does
    procedure = {
        "name": "release",
        "situation": "a release goes out",
        "steps": [f"step {i}: check the replica lag and the merge queue" for i in range(120)],
    }
    text = json.dumps(procedure)
    ch = _local_ch(_row("u", "s1", 1, text), _row("u", "s2", 2, text, memory_type="procedural"))
    chunk = _chunk("u", procedure)  # a chunk of its semantic (JSON) text
    assert await _set_chunk_rows(ch, _q(), [chunk]) == _named(chunk, "s1", 1, procedure)


@pytest.mark.asyncio
async def test_a_read_of_every_stage_one_writer_names_what_a_read_of_the_pool_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the chunk leg reads the writers of every set chunk stage 1 finds (`SetRowsAhead`): a
    # writer none of whose chunks was pooled changes nothing, and nothing is read again
    ch = _local_ch(_row("u", "s1", 1, LONG_V1), _row("v", "s2", 2, LONG_V1))
    chunk = _chunk("u", LONG_V1)
    early = read_set_rows(ch, _q(), {("bot", "u", "lesson_a"), ("bot", "v", "lesson_a")})
    again: list[Any] = []

    async def read_again(ch: Any, q: Any, keys: Any) -> pool.SetRows:
        again.append(keys)
        return pool.SetRows(frozenset(keys), [], {})

    monkeypatch.setattr(pool, "read_set_rows", read_again)
    named = await _set_chunk_rows(ch, _q(), [chunk], early)
    assert again == []
    assert named == _named(chunk, "s1", 1, LONG_V1)


@pytest.mark.asyncio
async def test_a_pooled_writer_the_early_read_left_out_is_read_after_it() -> None:
    ch = _local_ch(_row("u", "s1", 1, LONG_V1), _row("v", "s2", 2, LONG_V2))
    chunk = _chunk("u", LONG_V1)
    early = read_set_rows(ch, _q(), {("bot", "v", "lesson_a")})
    assert await _set_chunk_rows(ch, _q(), [chunk], early) == _named(chunk, "s1", 1, LONG_V1)


# The namespace's derived shadow, where a labelled row is stored, and a person's kept version
# of `lesson_a` there under label set 7: the shared row's identity under the other name.
SHADOW = naming.shadow_of("ns")


def _shared_and_kept() -> LocalCH:
    """The shared row of `lesson_a` in the namespace and the person's kept version of it in
    the shadow, each with its own value and tags."""
    return _local_ch(
        _row("u", "s1", 1, LONG_V1, tags="['team']"),
        _row("u", "s1", 2, LONG_V2, tags="['mine']", namespace=SHADOW, label_set=7),
    )


def _reader(*sets: int) -> SearchQuery:
    return _q(label=LabelScope(targets=("ns",), org="clickhouse", shadows={SHADOW: sets}))


def _by_passage(named: dict[Any, SetChunkRow]) -> dict[str, SetChunkRow]:
    return {chunk.sha: row for chunk, row in named.items()}


@pytest.mark.asyncio
async def test_a_shared_row_and_its_kept_version_each_name_their_own_chunks() -> None:
    # a reader of both rows: each chunk is named by the row stored where the chunk is, with
    # that row's version, tags and value, never by the other row of the identity
    shared, kept = _chunk("u", LONG_V1, namespace="ns"), _chunk("u", LONG_V2, namespace=SHADOW)
    named = await _set_chunk_rows(_shared_and_kept(), _reader(7), [shared, kept])
    assert _by_passage(named) == {
        shared.chunk_sha256: SetChunkRow(
            ("bot", "u", "s1"), 1, ("team",), "", False, sha256_value(LONG_V1), "semantic"
        ),
        kept.chunk_sha256: SetChunkRow(
            ("bot", "u", "s1"), 2, ("mine",), "", False, sha256_value(LONG_V2), "semantic"
        ),
    }


@pytest.mark.asyncio
async def test_a_kept_version_the_reader_does_not_read_leaves_the_shared_rows_chunk_named() -> None:
    # a reader of another set of the shadow: the newer kept version it may not read decides
    # nothing about the shared row it is served
    shared = _chunk("u", LONG_V1, namespace="ns")
    named = await _set_chunk_rows(_shared_and_kept(), _reader(8), [shared])
    assert _by_passage(named) == {
        shared.chunk_sha256: SetChunkRow(
            ("bot", "u", "s1"), 1, ("team",), "", False, sha256_value(LONG_V1), "semantic"
        )
    }


@pytest.mark.asyncio
async def test_each_chunk_folds_onto_the_hit_of_its_own_row() -> None:
    # the kept version's passage out-scores both rows: it lifts the kept row's hit alone,
    # and the shared row's hit keeps its own score and text
    def fact(namespace: str, score: float, text: str) -> SearchHit:
        return SearchHit(
            memory_key="lesson_a",
            memory_type="semantic",
            content_excerpt=text,
            distance=1.0 - score,
            rank_score=score,
            source="fact",
            identity=("bot", "u", "s1"),
            row_namespace=namespace,
        )

    shared = replace(_chunk("u", LONG_V1, namespace="ns"), rank_score=0.2)
    kept = replace(_chunk("u", LONG_V2, namespace=SHADOW), rank_score=0.9)
    pooled = [fact("ns", 0.5, "shared"), fact(SHADOW, 0.4, "kept"), shared, kept]
    folded = fold_set_chunks(pooled, await _set_chunk_rows(_shared_and_kept(), _reader(7), pooled))
    assert [
        (h.row_namespace, h.rank_score, h.content_excerpt, h.score_components["folded_chunks"])
        for h in folded
    ] == [(SHADOW, 0.9, kept.content_excerpt, 1.0), ("ns", 0.5, "shared", 1.0)]


@pytest.mark.asyncio
async def test_a_kept_edit_that_keeps_a_passage_names_only_its_own_chunk_of_it() -> None:
    # the kept version is an edit of the shared row that keeps passage 0, so the two rows'
    # chunk 0 have one index and hash. The newer kept version is served first and its value
    # cuts the shared row's chunk too: each chunk is named by the row stored where it is
    ch = _local_ch(
        _row("u", "s1", 1, LONG_V1, tags="['team']"),
        _row("u", "s1", 2, EDITED_V1, tags="['mine']", namespace=SHADOW, label_set=7),
    )
    shared, kept = _chunk("u", LONG_V1), _chunk("u", EDITED_V1, namespace=SHADOW)
    assert shared.chunk_sha256 == kept.chunk_sha256
    sha = shared.chunk_sha256
    in_namespace = SetChunkRow(
        ("bot", "u", "s1"), 1, ("team",), "", False, sha256_value(LONG_V1), "semantic"
    )
    in_shadow = SetChunkRow(
        ("bot", "u", "s1"), 2, ("mine",), "", False, sha256_value(EDITED_V1), "semantic"
    )
    named = await _set_chunk_rows(ch, _reader(7), [shared])
    assert named == {ChunkId("bot", "u", "lesson_a", 0, sha, "ns"): in_namespace}
    named = await _set_chunk_rows(ch, _reader(7), [shared, kept])
    assert named == {
        ChunkId("bot", "u", "lesson_a", 0, sha, "ns"): in_namespace,
        ChunkId("bot", "u", "lesson_a", 0, sha, SHADOW): in_shadow,
    }
