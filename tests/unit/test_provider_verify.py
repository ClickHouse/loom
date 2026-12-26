"""Publication requires a complete and internally consistent verification result."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.insights.store.provider_staging import SourceSchema, StagingNames, completion_marker
from server.insights.store.provider_target import target_marker
from server.insights.store.provider_verify import (
    verify_live_key_uniqueness,
    verify_reembedded_target,
)
from server.knowledge.domain import vector_copy
from tests.unit._fake_credentials import AWS_KEY_ID

_COLUMNS = ("embedding_model", "embedding", "memory_key_embedding", "verified", "tombstoned_at")


def _verification(table: str = "memory_embeddings", columns: tuple[str, ...] = _COLUMNS):
    names = StagingNames(uuid4(), table)
    schema = SourceSchema(uuid4(), "ReplacingMergeTree", columns, "a" * 64)
    snapshot, target = uuid4(), uuid4()
    result = {
        "source_rows": 3,
        "target_rows": 3,
        "missing": 0,
        "metadata_errors": 0,
        "vector_errors": 0,
        "emptied": 0,
    }
    client = AsyncMock()
    client.query_one.side_effect = [
        {"uuid": snapshot, "comment": completion_marker(names, schema)},
        {
            "uuid": target,
            "comment": target_marker(names, snapshot, "b" * 64),
            "engine": "ReplacingMergeTree",
        },
        result,
        {"uuid": schema.table_uuid, "engine": schema.engine, "sorting_key": "verified"},
        {"collisions": 0},
    ]
    return (names, schema, snapshot, target, "b" * 64), client, result


@pytest.fixture
def verification():
    return _verification()


@pytest.mark.asyncio
async def test_complete_verified_target_returns_logical_count(verification):
    args, client, _ = verification
    assert await verify_reembedded_target(*args, model="target", dimensions=3, ch=client) == 3
    sql, params = client.query_one.await_args_list[2].args
    assert "FULL OUTER JOIN" in sql and "FINAL" in sql
    assert "isNotDistinctFrom(s.`verified`, t.`verified`)" in sql
    assert "isNotDistinctFrom(s.`tombstoned_at`, t.`tombstoned_at`)" in sql
    assert "memory_key_embedding" in sql and "isFinite" in sql
    assert params == {"model": "target", "dim": 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["chunks", "memory_embeddings"])
async def test_a_chunk_may_leave_the_vector_its_copy_holds_out_beside_its_width(table):
    """A rebuilt chunk of a namespace whose vector is in its copy is staged again without
    it, its width kept: no vector error and no lost vector, where a mirror's or a
    shadow's chunk, and a row of any other table, must hold the vector its width names."""
    columns = ("embedding_model", "namespace", "embedding", "embedding_dim", "verified")
    args, client, _ = _verification(table, columns)
    assert await verify_reembedded_target(*args, model="target", dimensions=3, ch=client) == 3
    sql, _ = client.query_one.await_args_list[2].args
    width = "t.`embedding_dim` != length(t.`embedding`)"
    keeps = vector_copy.keeps_vector_sql("t.namespace")
    copied = f"({width} AND NOT (empty(t.`embedding`) AND NOT {keeps}))"
    staged = "(empty(t.`embedding`) AND t.embedding_dim = 0 AND (arrayExists("
    if table == "chunks":
        assert copied in sql and staged in sql and " OR s.embedding_dim > 0)" in sql
    else:
        assert width in sql and copied not in sql and staged not in sql


def _emptied_rows(texts: list[str]) -> list[list[dict]]:
    """The two reads of one page: the target's empty ordinals, then their snapshot text.
    The fixture's table has two vector columns; the first is the one left empty."""
    ordinals = [4 + i for i in range(len(texts))]
    return [
        [{"ordinal": o, "emptied": [True, False]} for o in ordinals],
        [
            {"ordinal": o, "text": t, "has_vector": [True, True], "live": True}
            for o, t in zip(ordinals, texts, strict=True)
        ],
    ]


@pytest.mark.asyncio
async def test_an_emptied_passage_that_reads_as_a_credential_verifies(verification):
    args, client, result = verification
    result["emptied"] = 2
    client.query_all.side_effect = _emptied_rows([f"key {AWS_KEY_ID}", f"also {AWS_KEY_ID}"])
    count = await verify_reembedded_target(
        *args, model="target", dimensions=3, text_column="content", ch=client
    )
    assert count == 3
    target_sql, source_sql = (c.args[0] for c in client.query_all.await_args_list)
    # A page of the target's empty ordinals, then the snapshot text of those only.
    assert "_loom_rebuild_ordinal > {after:UInt64}" in target_sql and "LIMIT" in target_sql
    assert "(`embedding`.size0 = 0 OR `memory_key_embedding`.size0 = 0)" in target_sql
    assert "AS emptied" in target_sql
    assert "AND isNull(tombstoned_at)" in target_sql  # a tombstone is staged empty
    assert "IN {ordinals:Array(UInt64)}" in source_sql and "`content` AS text" in source_sql
    assert "JOIN" not in target_sql + source_sql
    assert client.query_all.await_args_list[1].args[1] == {"ordinals": [4, 5]}


@pytest.mark.asyncio
async def test_an_emptied_plain_passage_fails_verification(verification):
    args, client, result = verification
    result["emptied"] = 2
    client.query_all.side_effect = _emptied_rows([f"key {AWS_KEY_ID}", "a plain turn"])
    with pytest.raises(ValueError, match="failed verification"):
        await verify_reembedded_target(
            *args, model="target", dimensions=3, text_column="content", ch=client
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    [
        # An all-zero placeholder in the emptied column, which rebuilds empty.
        {"has_vector": [False, True], "live": True},
        # A tombstoned row, which rebuilds empty.
        {"has_vector": [True, True], "live": False},
    ],
)
async def test_an_emptied_row_that_lost_no_vector_is_not_counted(verification, source):
    """Plain text, yet accepted: the row's source held no real vector in the emptied
    column, or the row is tombstoned."""
    args, client, result = verification
    result["emptied"] = 1
    client.query_all.side_effect = [
        [{"ordinal": 4, "emptied": [True, False]}],
        [{"ordinal": 4, "text": "a plain turn", **source}],
    ]
    count = await verify_reembedded_target(
        *args, model="target", dimensions=3, text_column="content", ch=client
    )
    assert count == 3


@pytest.mark.asyncio
async def test_the_emptied_ordinals_are_read_a_page_at_a_time(verification, monkeypatch):
    from server.insights.store import provider_verify

    monkeypatch.setattr(provider_verify, "_EMPTIED_PAGE", 2)
    args, client, result = verification
    result["emptied"] = 3
    first, first_text = _emptied_rows([f"key {AWS_KEY_ID}", f"key {AWS_KEY_ID}"])
    client.query_all.side_effect = [
        first,
        first_text,
        [{"ordinal": 12, "emptied": [True, False]}],
        [{"ordinal": 12, "text": f"key {AWS_KEY_ID}", "has_vector": [True, True], "live": True}],
    ]
    count = await verify_reembedded_target(
        *args, model="target", dimensions=3, text_column="content", ch=client
    )
    assert count == 3
    afters = [c.args[1].get("after") for c in client.query_all.await_args_list]
    assert afters == [0, None, 5, None]


@pytest.mark.asyncio
async def test_an_emptied_row_fails_a_table_that_holds_no_passages(verification):
    args, client, result = verification
    result["emptied"] = 1
    with pytest.raises(ValueError, match="failed verification"):
        await verify_reembedded_target(*args, model="target", dimensions=3, ch=client)
    client.query_all.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["missing", "metadata_errors", "vector_errors", "emptied"])
async def test_any_error_blocks_publication(verification, field):
    args, client, result = verification
    result[field] = 1
    with pytest.raises(ValueError, match="failed verification"):
        await verify_reembedded_target(*args, model="target", dimensions=3, ch=client)


@pytest.mark.asyncio
async def test_different_row_counts_block_publication(verification):
    args, client, result = verification
    result["target_rows"] = 2
    with pytest.raises(ValueError, match="failed verification"):
        await verify_reembedded_target(*args, model="target", dimensions=3, ch=client)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, True, "0", None])
async def test_unknown_or_malformed_counts_are_not_success(verification, bad):
    args, client, result = verification
    result["vector_errors"] = bad
    with pytest.raises(ValueError, match="Cannot establish"):
        await verify_reembedded_target(*args, model="target", dimensions=3, ch=client)


@pytest.mark.asyncio
async def test_different_ordinals_with_same_live_key_block_publication(verification):
    args, client, _ = verification
    names, schema = args[:2]
    client.query_one.side_effect = [
        {"uuid": schema.table_uuid, "engine": schema.engine, "sorting_key": "verified"},
        {"collisions": 1},
    ]
    with pytest.raises(ValueError, match="collide"):
        await verify_live_key_uniqueness(names, schema, client)
    (sql,) = client.query_one.await_args.args
    assert "GROUP BY `verified` HAVING count() > 1" in sql
    assert "_loom_rebuild_ordinal" not in sql
    client.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "lower(verified)", "verified; DROP TABLE loom.memory"])
async def test_unrecognized_sorting_expression_is_not_interpolated(verification, key):
    args, client, _ = verification
    names, schema = args[:2]
    client.query_one.side_effect = [
        {"uuid": schema.table_uuid, "engine": schema.engine, "sorting_key": key},
    ]
    with pytest.raises(ValueError, match="Unsupported"):
        await verify_live_key_uniqueness(names, schema, client)
    client.query_one.assert_awaited_once()


@pytest.mark.asyncio
async def test_replaced_live_table_blocks_key_verification(verification):
    args, client, _ = verification
    names, schema = args[:2]
    client.query_one.side_effect = [
        {"uuid": uuid4(), "engine": schema.engine, "sorting_key": "verified"},
    ]
    with pytest.raises(ValueError, match="identity changed"):
        await verify_live_key_uniqueness(names, schema, client)
    client.query_one.assert_awaited_once()
