"""The lexical leg finds stored underscore identifiers whole; it and its candidate count
read their lookups off the text index; a part written with no index answers as an indexed
one; and on a chunk's versions in the parts its inserts write both answer alike with the
text index's direct read on and off, as does the previous build's token check. The tokenizer
a lookup takes on a part with no index and the direct read are version dependent, so the
oldest ClickHouse release Loom runs on runs these cases too."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.domain.extract.tokenize import code_tokens, lexemes_text
from server.code.store.index import CodeRepo
from server.code.store.index import search as search_store
from server.core.ch import get_client, set_query_tag
from server.core.ch_names import split_table
from tests.integration._resources import unique_org

pytestmark = pytest.mark.oldest_clickhouse

_COLUMNS = ["org", "namespace", "embedding_model", "path", "chunk_id", "lexemes", "embedding"]


@pytest.mark.asyncio
async def test_the_leg_finds_stored_identifiers_whole(ch_client: Any) -> None:
    org, ns = unique_org("lexical-whole"), "code"
    ch_client.insert(
        "loom.code_chunks",
        [
            [org, ns, "m", path, uuid.uuid4(), lexemes, [0.0] * 3072]
            for path, lexemes in [
                ("src/constructor.py", "__init__"),
                ("src/private.py", "_private"),
                ("src/underscores.py", "__"),
                ("src/quota.py", "quota_store quota store"),
                ("src/partials.py", "init private"),
            ]
        ],
        column_names=_COLUMNS,
    )
    client = get_client()
    await client.connect()
    set_query_tag("test.code.lexical_lookup")
    repo = CodeRepo(client)
    for query, expected in [
        ("__init__", "src/constructor.py"),
        ("_private", "src/private.py"),
        ("__", "src/underscores.py"),
        ("quota_store", "src/quota.py"),
    ]:
        tokens = code_tokens(query)
        rows = await repo.lexical_search_chunks(org, ns, "m", tokens, [1.0] * len(tokens))
        assert [r["path"] for r in rows] == [expected]
        assert rows[0]["lex_score"] == len(tokens)


@pytest.fixture
def code_chunks_merges_paused(ch_client: Any) -> Iterator[None]:
    """Merges of loom.code_chunks paused for the case: a merge builds the text index on the
    part it writes, so a part written without it would not stay one."""
    ch_client.command("SYSTEM STOP MERGES loom.code_chunks")
    try:
        yield
    finally:
        ch_client.command("SYSTEM START MERGES loom.code_chunks")


@pytest.mark.asyncio
@pytest.mark.usefixtures("code_chunks_merges_paused")
async def test_a_part_written_before_the_index_answers_as_an_indexed_one(
    ch_client: Any,
) -> None:
    org, ns = unique_org("lexical-unindexed"), "code"
    whole = lexemes_text("__init__ quota_store")
    ch_client.insert(
        "loom.code_chunks",
        [[org, ns, "m", "src/indexed.py", uuid.uuid4(), whole, [0.0] * 3072]],
        column_names=_COLUMNS,
    )
    # A part with no skip index, so none on lexemes, as a part written before the migration
    # has none. Its partial row matches `__init__` only if the lookup splits the token on
    # non-alphanumerics.
    ch_client.insert(
        "loom.code_chunks",
        [
            [org, ns, "m", path, uuid.uuid4(), lexemes, [0.0] * 3072]
            for path, lexemes in [("src/plain.py", whole), ("src/partial.py", "init quota")]
        ],
        column_names=_COLUMNS,
        settings={"materialize_skip_indexes_on_insert": 0},
    )
    db, table = split_table("loom.code_chunks")
    parts = ch_client.query(
        "SELECT c.path, p.secondary_indices_uncompressed_bytes > 0"
        " FROM (SELECT path, _part AS part FROM loom.code_chunks"
        " WHERE org = {org:String} AND namespace = {ns:String}) AS c"
        " INNER JOIN system.parts AS p ON p.name = c.part"
        " WHERE p.database = {db:String} AND p.table = {table:String} AND p.active"
        " ORDER BY c.path",
        parameters={"org": org, "ns": ns, "db": db, "table": table},
    ).result_rows
    assert [(path, bool(indexed)) for path, indexed in parts] == [
        ("src/indexed.py", True),
        ("src/partial.py", False),
        ("src/plain.py", False),
    ]
    client = get_client()
    await client.connect()
    set_query_tag("test.code.lexical_unindexed")
    repo = CodeRepo(client)
    tokens = code_tokens("__init__ quota_store")
    rows = await repo.lexical_search_chunks(org, ns, "m", tokens, [1.0] * len(tokens))
    assert sorted((r["path"], r["lex_score"]) for r in rows) == [
        ("src/indexed.py", 4.0),
        ("src/partial.py", 1.0),
        ("src/plain.py", 4.0),
    ]
    assert await repo.lexical_candidate_counts(org, [ns], "m", tokens) == {ns: 3}
    # The previous build's token check admits the same rows on both parts.
    admitted = ch_client.query(
        "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND tombstoned_at IS NULL"
        " AND hasAnyTokens(lexemes, {joined:String}) ORDER BY path",
        parameters={"org": org, "ns": ns, "joined": " ".join(tokens)},
    ).result_rows
    assert [r[0] for r in admitted] == ["src/indexed.py", "src/partial.py", "src/plain.py"]


class _Recorder:
    """Each statement, its parameters and its settings, unsent."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None, **_: Any
    ) -> Any:
        self.calls.append((sql, dict(params or {}), dict(settings or {})))
        return []


@pytest.mark.asyncio
async def test_the_leg_and_its_count_read_their_lookups_off_the_index(ch_client: Any) -> None:
    org, ns = unique_org("lexical-plan"), "code"
    # An empty table plans no read at all, so the case writes a chunk of its own first.
    row = [org, ns, "m", "src/quota.py", uuid.uuid4(), lexemes_text("quota_store"), [0.0] * 3072]
    ch_client.insert("loom.code_chunks", [row], column_names=_COLUMNS)
    recorder = _Recorder()
    repo = CodeRepo(recorder)
    tokens = code_tokens("__init__ quota_store")
    await repo.lexical_search_chunks(org, ns, "m", tokens, [1.0] * len(tokens))
    await repo.lexical_candidate_counts(org, [ns], "m", tokens)
    assert len(recorder.calls) == 2
    for sql, params, sent in recorder.calls:
        explain = ch_client.query("EXPLAIN actions = 1 " + sql, parameters=params, settings=sent)
        plan = [str(r[0]) for r in explain.result_rows]
        start = next(
            i for i, line in enumerate(plan) if "ReadFromMergeTree (loom.code_chunks)" in line
        )
        read = next(line for line in plan[start:] if "Output:" in line)
        assert "__text_index_idx_code_chunks_lexeme_tokens_hasAnyTokens" in read
        assert "lexemes" not in read


@pytest.mark.asyncio
async def test_the_direct_read_answers_alike_on_versioned_parts(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("lexical-direct"), "code"
    ids = {name: uuid.uuid4() for name in ("kept", "moved", "gone", "other")}
    first = [
        ("src/kept.py", "kept", lexemes_text("__init__ quota_store")),
        ("src/moved.py", "moved", lexemes_text("quota_store")),
        ("src/gone.py", "gone", "__init__"),
        ("src/other.py", "other", "parse"),
    ]
    # Each insert is a part of its own: every chunk, then a newer version of two of them,
    # one a tombstone. A moved version and a tombstone keep the chunk's lexemes, as
    # `moved_of` and `tombstone_of` do.
    ch_client.insert(
        "loom.code_chunks",
        [[org, ns, "m", path, ids[name], lexemes, [0.0] * 3072] for path, name, lexemes in first],
        column_names=_COLUMNS,
    )
    ch_client.insert(
        "loom.code_chunks",
        [[org, ns, "m", "src/moved.py", ids["moved"], lexemes_text("quota_store"), [0.0] * 3072]],
        column_names=_COLUMNS,
    )
    ch_client.insert(
        "loom.code_chunks",
        [[org, ns, "m", "src/gone.py", ids["gone"], "__init__", [0.0] * 3072, datetime.now(UTC)]],
        column_names=[*_COLUMNS, "tombstoned_at"],
    )
    client = get_client()
    await client.connect()
    set_query_tag("test.code.lexical_direct_read")
    repo = CodeRepo(client)
    tokens = code_tokens("__init__ quota_store")

    async def answer() -> tuple[list[tuple[str, float]], dict[str, int]]:
        rows = await repo.lexical_search_chunks(org, ns, "m", tokens, [1.0] * len(tokens))
        counts = await repo.lexical_candidate_counts(org, [ns], "m", tokens)
        return [(r["path"], r["lex_score"]) for r in rows], counts

    direct = await answer()
    off = {**search_store._LEXICAL_INDEX_SETTINGS, "query_plan_direct_read_from_text_index": 0}
    monkeypatch.setattr(search_store, "_LEXICAL_INDEX_SETTINGS", off)
    assert await answer() == direct
    assert direct == (
        [("src/kept.py", 4.0), ("src/moved.py", 3.0)],
        {ns: 2},
    )
    # The previous build checks the tokens joined by spaces with the two-argument form
    # first; under the index's tokenizer it still admits every chunk that holds one whole.
    admitted = ch_client.query(
        "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND tombstoned_at IS NULL"
        " AND hasAnyTokens(lexemes, {joined:String}) ORDER BY path",
        parameters={"org": org, "ns": ns, "joined": " ".join(tokens)},
    ).result_rows
    assert [r[0] for r in admitted] == ["src/kept.py", "src/moved.py"]
