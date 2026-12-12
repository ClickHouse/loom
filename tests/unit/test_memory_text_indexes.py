"""The text indexes of loom.memory_embeddings and loom.memory_evidence.

memory_embeddings carries two, one on each of the spelling lookup's word
columns (content_excerpt_cased and content_excerpt_plain): each posting list
holds exactly the rows the lookup counts for a word. content_excerpt_lc,
content_excerpt_stem and content_excerpt_lemma keep none: the lexical legs OR
them together, and with a memory_key or cosine disjunct, so an index on one
keeps every granule, and real queries kept every granule even on stem and
lemma. memory_evidence carries one, on content_lc, which session search's words
ranking narrows by (server/knowledge/store/session_lexical.py)."""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR
from tests.unit.schema_ddl import ddl

WORD_INDEXES = {
    "content_excerpt_cased_text": "content_excerpt_cased",
    "content_excerpt_plain_text": "content_excerpt_plain",
}
DROPPED = ("content_excerpt_stem_text", "content_excerpt_lemma_text", "content_excerpt_text")


def test_the_spelling_word_columns_carry_the_only_text_indexes() -> None:
    table = ddl("memory_embeddings")
    for name, column in WORD_INDEXES.items():
        assert f"`{column}` String MATERIALIZED" in table
        assert (
            f"INDEX {name} {column} TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000"
            in table
        )
    assert table.count("TYPE text(") == len(WORD_INDEXES)
    # Built in merges: an excluded index would cover only unmerged parts.
    settings = table[table.index("\nSETTINGS ") :]
    assert all(name not in settings for name in WORD_INDEXES)


def test_the_lexical_columns_keep_no_index() -> None:
    table = ddl("memory_embeddings")
    for name in DROPPED:
        assert f"INDEX {name} " not in table, f"{name} still declared in schema.sql"
    # The columns the lexical predicates read stay; only their posting lists went.
    assert "`content_excerpt_stem` String MATERIALIZED" in table
    assert "`content_excerpt_lemma` String DEFAULT ''" in table
    assert "`content_excerpt_lc` String MATERIALIZED" in table
    # The last INDEX line closes the column list without a trailing comma.
    body = table[: table.index("\n)\nENGINE")]
    last = [ln for ln in body.splitlines() if ln.strip()][-1].rstrip()
    assert last.startswith("    INDEX ") and not last.endswith(","), last


def test_the_migration_builds_nothing_at_boot() -> None:
    sql = (MIGRATIONS_DIR / "185_memory_spelling_word_indexes.sql").read_text()
    body = "\n".join(ln for ln in sql.splitlines() if not ln.lstrip().startswith("--"))
    assert "ADD INDEX IF NOT EXISTS content_excerpt_cased_text" in body
    assert "MATERIALIZE INDEX" not in body and "MATERIALIZE COLUMN" not in body


def test_memory_evidence_indexes_content_lc_alone() -> None:
    table = ddl("memory_evidence")
    assert "`content_lc` String MATERIALIZED lowerUTF8(content)" in table
    index = "INDEX content_lc_text content_lc TYPE text(tokenizer = splitByNonAlpha)"
    # The one text index; the other index is the session erasure's bloom filter.
    assert index in table and table.count("TYPE text(") == 1
    assert "INDEX session_id_bloom session_id TYPE bloom_filter(0.01)" in table
    # Built in merges: an excluded index would cover only unmerged parts.
    assert "content_lc_text" not in table[table.index("\nSETTINGS ") :]
