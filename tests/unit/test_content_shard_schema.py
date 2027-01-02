"""The content shards' schema (docs/architecture/content-shards.md), read from the text of
`schemas/content_migrations/`: every table's key, identity, settings, partition and the
columns its readers and passes rely on, the generated `schemas/content_schema.sql`, the
registries that classify each table, and the runner's refusal and pool figure. CH-free."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from scripts.codegen import content_schema
from scripts.gates.testsupport.fault_gate import census as fault_census
from server.core import label_scope
from server.core.schema import content_migrate
from server.core.schema.journal import split_statements
from server.erasure.store import census
from server.knowledge.domain import content_batch as cb
from server.knowledge.store import content_postings as postings_store
from server.knowledge.store import shard_writes
from tests.unit.schema_ddl import columns as cell_columns
from tests.unit.schema_ddl import tables as cell_tables

TABLES = content_schema.tables()
DERIVED = {"postings", "term_df", "chunk_terms", "vectors", "vector_codes", "vector_centres"} | {
    "pair_postings",
    "access_principal_groups",
    "term_changes",
    "vector_codes_org",
}
IDENTITY = ("org", "namespace", "agent", "user_id", "session_id")
GiB = 1 << 30
PARTITIONED = {"heads", "segments", "vectors", "vector_codes", "postings", "chunk_terms"} | {
    "pair_postings",
    "access_principal_groups",
    "document_blobs",
}
# The tables whose key puts the write-ordered content version ahead of (org_id, ns_id).
WRITE_ORDERED = {"segments", "vectors", "chunk_terms"}
# The tables whose key puts when a row was queued between org_id and ns_id: the embedding
# drain reads an org's queue newest first.
QUEUE_ORDERED = {"embed_queue"}
# The org lists' code rows, keyed by the org and its list ahead of the namespace, so a
# probed list is one range of each part across the org's namespaces, and partitioned by the
# list.
ORG_ORDERED = {"vector_codes_org"}
# Each table's merge ceiling: heads' 8 GiB, postings' and pair postings' 128 GiB (16 and 19
# parts a partition), and 4 GiB for every other table.
CEILINGS = {"heads": 8 * GiB, "postings": 128 * GiB, "pair_postings": 128 * GiB}
# The cell's per-document tables whose content documents' rows live on the shards.
MOVED = set(census.CONTENT_MOVED)
# The columns a moved table adds to the cell table's, besides a sealed column's `_enc`.
MOVED_ADDS = {"org_id", "ns_id", "doc_key", "content_version", "ins_time"}
# The cell's label columns that a moved table which carries removals on the cell
# (`label_scope.CARRYING_DERIVED`) leaves out: a shard serves the rows of each but
# `document_marks` only through their head, which carries the label, and no mark episode,
# which carries the label of the document version it describes, until its copy carries
# them and `withheld`.
DROPPED = {
    **dict.fromkeys(
        ("document_facets", "item_derivations", "item_links", "item_link_ends"),
        {"label_set_id", "reach_removed"},
    ),
    "document_marks": {"label_set_id", "reach_removed", "withheld"},
}
# The tables the cell keeps (drafts, ingestions, uploads, decisions, removal records, kept
# items, the catalogue index).
KEPT = {
    "documents",
    "chunks",
    "document_drafts",
    "knowledge_ingestions",
    "knowledge_uploads",
    "decision_sources",
    "document_removals",
    "knowledge_source_kept_items",
    "knowledge_catalog_index",
}
SHARD_OWN = {
    "placement",
    "heads",
    "segments",
    "vectors",
    "vector_codes",
    "vector_codes_org",
    "vector_centres",
    "access_principal_groups",
    "postings",
    "pair_postings",
    "term_df",
    "term_changes",
    "chunk_terms",
    "access_groups",
    "access_members",
    "sync_entries",
    "embed_queue",
    "metering",
    "writer_epochs",
    "held_keys",
    "document_blobs",
    "pass_marks",
    "hold_waits",
    "pass_sets",
}


def _key(name: str) -> tuple[str, ...]:
    return tuple(c.strip() for c in TABLES[name].clause("ORDER BY").strip("()").split(","))


def _setting(name: str, key: str) -> str | None:
    return TABLES[name].settings.get(key)


def _sealed(column: str) -> bool:
    return column == "enc" or column.endswith("_enc")


def test_the_set_is_the_shard_tables_and_the_moved_tables() -> None:
    assert set(TABLES) == SHARD_OWN | MOVED
    assert not KEPT & set(TABLES)
    # Each moved table is one of the cell's, and each kept one stays there.
    assert MOVED | KEPT <= set(cell_tables())
    assert fault_census.shard_tables(content_schema.ROOT) == set(TABLES)


def test_every_key_leads_with_the_directory_ids() -> None:
    for name in TABLES:
        key = _key(name)
        if name in ORG_ORDERED:
            assert key[0] == "org_id" and "ns_id" in key, name
        elif name in QUEUE_ORDERED:
            assert key[1] == "ins_time", name
            assert (key[0], key[2]) == ("org_id", "ns_id"), name
        else:
            lead = key[1:3] if name in WRITE_ORDERED else key[:2]
            assert lead == ("org_id", "ns_id"), name
        assert TABLES[name].columns["org_id"] == "UInt64", name
        assert TABLES[name].columns["ns_id"] == "UInt64", name


def test_the_identity_tuple_is_on_every_row_but_the_derived_ones() -> None:
    for name, table in TABLES.items():
        held = [c for c in IDENTITY if c in table.columns]
        assert held == ([] if name in DERIVED else list(IDENTITY)), name
        if name not in DERIVED:
            assert table.columns["user_id"] == "String DEFAULT '-'", name
            assert table.columns["session_id"] == "String DEFAULT '-'", name


def test_ins_time_is_on_every_row_but_the_term_tables() -> None:
    for name, table in TABLES.items():
        if name in {"postings", "pair_postings", "term_df", "term_changes"}:
            assert "ins_time" not in table.columns, name
        elif name == "access_principal_groups":
            # An AggregatingMergeTree keeps a column outside its key as an aggregate.
            assert table.columns["ins_time"] == (
                "SimpleAggregateFunction(max, DateTime64(3)) DEFAULT now64(3)"
            )
        else:
            assert table.columns["ins_time"] == "DateTime64(3) DEFAULT now64(3)", name


def test_every_table_keeps_its_index_and_merges_under_a_ceiling() -> None:
    for name in TABLES:
        assert _setting(name, "primary_key_lazy_load") == "0", name
        # Marks load as reads need them, and services cache parts as reads fetch them.
        assert _setting(name, "prewarm_mark_cache") is None, name
        assert _setting(name, "cache_populated_by_fetch") is None, name
        assert _setting(name, "non_replicated_deduplication_window") == "1000", name
        ceiling = CEILINGS.get(name, 4 * GiB)
        assert _setting(name, "max_bytes_to_merge_at_max_space_in_pool") == str(ceiling), name
        assert (
            _setting(name, "number_of_free_entries_in_pool_to_lower_max_size_of_merge")
            == "{free_entries_to_lower_merges}"
        ), name


def test_heads() -> None:
    heads = TABLES["heads"]
    assert heads.clause("ENGINE =") == "ReplacingMergeTree(head_version)"
    assert _key("heads") == ("org_id", "ns_id", "doc_key", "content_version")
    cols = heads.columns
    for column in (
        "content_version",
        "head_version",
        "state",
        "actor",
        "source_class",
        "author_kind",
        "source_id",
        "access_group",
        "key_no",
        "wrapped_key",
        "enc",
        "title",
        "tags",
        "revision",
        "content_sha256",
        "erased_hashes",
        "published_by",
        "protected_by",
        "writer_bucket",
        "retention_days",
    ):
        assert column in cols, column
    assert cols["doc_key"] == "FixedString(16)"
    assert cols["content_version"] == cols["head_version"] == "UInt64"
    assert cols["state"] == (
        "Enum8('live' = 1, 'superseded' = 2, 'deleted' = 3, 'withdrawn' = 4, 'erased' = 5, "
        "'taken_back' = 6)"
    )
    # Every state the writer writes is one the column holds.
    states = set(re.findall(r"'(\w+)' = \d+", cols["state"]))
    assert {*cb.STATE_OF.values(), cb.WITHDRAWN, "superseded"} - {""} <= states
    assert cols["key_no"].startswith("UInt16")
    assert cols["source_id"].startswith("UUID")
    # The time a copy's access list was read, which its access group leaves out.
    assert cols["access_checked_at"] == "String DEFAULT ''"
    assert cols["hidden_checked"].startswith("UInt8")
    assert cols["hidden_visible"].startswith("Array(UInt64)")
    assert cols["hidden_reviewed"].startswith("Array(UInt64)")
    assert "hidden_visible_by" in cols and "hidden_visible_at" in cols
    assert "hidden" not in cols
    assert set(label_scope.HEAD_COLUMNS) <= set(cols)
    assert int(_setting("heads", "min_bytes_for_wide_part") or 0) > GiB  # compact parts
    assert _setting("heads", "enable_block_number_column") == "1"
    assert _setting("heads", "enable_block_offset_column") == "1"
    assert _setting("heads", "index_granularity") == "256"
    assert _setting("heads", "min_compress_block_size") == "4096"
    assert _setting("heads", "max_compress_block_size") == "4096"
    # Its merges write their parts through the writer service's cache, six at the ceiling.
    assert _setting("heads", "merge_max_bytes_to_prewarm_cache") == str(8 * GiB)
    assert _setting("heads", "merge_total_max_bytes_to_prewarm_cache") == str(
        content_migrate.MERGES_AT_CEILING * 8 * GiB
    )
    # A filtered search finds its documents through the tags and session indexes, a list of
    # deleted documents the recent deletions through `deleted_at`'s.
    assert heads.indexes == {
        "ins_time_minmax": "ins_time TYPE minmax GRANULARITY 1",
        "tags_bloom": "tags TYPE bloom_filter(0.001) GRANULARITY 1",
        "session_bloom": "session_id TYPE bloom_filter(0.001) GRANULARITY 1",
        "deleted_minmax": "deleted_at TYPE minmax GRANULARITY 1",
    }


def test_the_chunk_tables_carry_the_hidden_flags_and_codes_do_not() -> None:
    for name in ("segments", "postings", "pair_postings", "vectors"):
        assert TABLES[name].columns["hidden"].startswith("UInt8"), name
        assert TABLES[name].columns["hidden_passage"].startswith("UInt64"), name
    assert TABLES["segments"].columns["hidden_reason"].startswith("LowCardinality(String)")
    assert not {"hidden", "hidden_passage"} & set(TABLES["vector_codes"].columns)


def test_segments_postings_and_vectors() -> None:
    assert _key("segments") == ("content_version", "org_id", "ns_id", "doc_key", "chunk")
    assert _setting("segments", "index_granularity") == "256"
    assert TABLES["segments"].indexes == {}
    # A segment's span and its version's chunk count are plain, so a read sizes and picks
    # segments without opening them.
    for column in ("window_start", "window_end", "text_end", "chunk_count"):
        assert TABLES["segments"].columns[column] == "UInt32"
    postings = TABLES["postings"]
    # A term's postings by 10-bit impact level, 0 the heaviest, then by the first 8 bytes of
    # the document key.
    assert _key("postings") == (
        *("org_id", "ns_id", "term", "level"),
        *("doc_key8", "content_version", "chunk"),
    )
    assert "bucket" not in postings.columns
    assert postings.columns["level"] == "UInt16"
    assert postings.columns["doc_key8"] == "UInt64"
    assert postings.columns["term"] == "UInt64"
    # The version's access-group index, as a code row carries it.
    assert postings.columns["group_index"] == "UInt32"
    assert _setting("postings", "index_granularity") == "2048"
    assert _setting("postings", "min_compress_block_size") == "4096"
    assert _setting("postings", "max_compress_block_size") == "4096"
    assert _setting("postings", "max_bytes_to_merge_at_max_space_in_pool") == str(128 * GiB)
    # A chunk's kept-term pairs: postings in every column, key, partition and setting, at
    # granularity 256, since a pair is read to a limit of a few thousand rows a namespace.
    pairs = TABLES["pair_postings"]
    assert pairs.columns == postings.columns
    assert pairs.clauses == postings.clauses
    assert pairs.settings == {**postings.settings, "index_granularity": "256"}
    assert _key("vectors") == ("content_version", "org_id", "ns_id", "doc_key", "chunk", "model")
    vectors = TABLES["vectors"]
    assert _setting("vectors", "index_granularity") == "8"
    assert int(_setting("vectors", "min_bytes_for_wide_part") or 0) > 4 * GiB
    assert _setting("vectors", "enable_block_number_column") == "1"
    assert _setting("vectors", "enable_block_offset_column") == "1"
    assert _setting("vectors", "merge_max_bytes_to_prewarm_cache") == str(4 * GiB)
    # Six merges at the ceiling: the runner's figure.
    assert _setting("vectors", "merge_total_max_bytes_to_prewarm_cache") == str(
        content_migrate.MERGES_AT_CEILING * 4 * GiB
    )
    assert vectors.columns["vector"] == "Array(Int8)"
    assert vectors.columns["scale"] == "Float32"
    assert vectors.columns["input_hmac"] == "FixedString(32)"
    assert not [c for c in vectors.columns if _sealed(c)]


def test_chunk_terms_are_keyed_and_kept_as_vectors_are() -> None:
    terms = TABLES["chunk_terms"]
    assert terms.clause("ENGINE =") == "MergeTree"
    assert _key("chunk_terms") == ("content_version", "org_id", "ns_id", "doc_key", "chunk")
    assert _key("chunk_terms") == _key("vectors")[:-1]
    assert list(terms.columns) == [
        *("org_id", "ns_id", "doc_key", "content_version", "chunk"),
        *("terms", "tfs", "chunk_length", "ins_time", "keys"),
    ]
    # The low 32 bits of each term id, each term's count at the same position.
    assert terms.columns["terms"] == "Array(UInt32)"
    assert terms.columns["tfs"] == "Array(UInt16)"
    assert terms.columns["chunk_length"] == "UInt32"
    # The keyed HMAC of each of the chunk's exact lookup keys, never the key, found by a
    # bloom filter over 64 rows, as `discussion_turns.speaker_keys` is.
    assert terms.columns["keys"] == "Array(String) DEFAULT []"
    assert terms.indexes == {"keys_bloom": "keys TYPE bloom_filter(0.01) GRANULARITY 8"}
    assert terms.columns["doc_key"] == TABLES["vectors"].columns["doc_key"] == "FixedString(16)"
    # Vectors' granularity, compact parts and patch-part deletes.
    assert _setting("chunk_terms", "index_granularity") == _setting("vectors", "index_granularity")
    assert _setting("chunk_terms", "index_granularity") == "8"
    for setting in (
        "min_bytes_for_wide_part",
        "enable_block_number_column",
        "enable_block_offset_column",
    ):
        assert _setting("chunk_terms", setting) == _setting("vectors", setting), setting
    assert int(_setting("chunk_terms", "min_bytes_for_wide_part") or 0) > 4 * GiB
    assert terms.clause("PARTITION BY") == TABLES["vectors"].clause("PARTITION BY")


def _dropped(statement: str) -> str | None:
    found = re.fullmatch(r"DROP TABLE IF EXISTS (\w+)", statement)
    return found[1] if found else None


def test_a_file_drops_a_table_only_after_refusing_a_shard_where_it_holds_rows() -> None:
    remade: list[str] = []
    for path in content_migrate.migration_files():
        statements = split_statements(path.read_text())
        dropped = [name for s in statements if (name := _dropped(s))]
        if not dropped:
            continue
        # The file refuses a shard whose tables it drops hold a row before it drops one: by
        # counting the one table's rows, which skips those a lightweight delete hid, once a
        # first statement made the table as the file leaves it, so a run cut after the drop
        # has a table to count when it runs the file again; or, in the files before that
        # form, first, by `system.tables.total_rows`, which counts the hidden rows.
        if statements[1].startswith("SELECT throwIf(count() > 0, "):
            [table] = dropped
            made, refusal, drop = statements[:3]
            assert made.startswith(f"CREATE TABLE IF NOT EXISTS {table}\n"), path.name
            assert made == statements[-1], path.name
            assert refusal.endswith(f"\nFROM {table}"), path.name
            assert drop == f"DROP TABLE IF EXISTS {table}", path.name
        else:
            refusal = statements[0]
            assert refusal.startswith("SELECT throwIf(countIf(total_rows > 0) > 0, "), path.name
            assert refusal.endswith(
                "FROM system.tables\nWHERE database = currentDatabase() AND name IN "
                f"({', '.join(repr(n) for n in dropped)})"
            ), path.name
        remade += dropped
    # The embedding queue's file made it again.
    assert "embed_queue" in remade
    # The lexical layout made postings and term_df again.
    assert {"postings", "term_df"} <= set(remade)


def test_the_granularity_file_changes_only_the_postings_granularity() -> None:
    files = content_migrate.migration_files()
    [step] = [f for f in files if f.name.endswith("_postings_granularity.sql")]
    before = content_schema.tables([f for f in files if f.name < step.name])
    after = content_schema.tables([f for f in files if f.name <= step.name])
    assert after.keys() == before.keys()
    assert [name for name in after if after[name] != before[name]] == ["postings"]
    old, new = before["postings"], after["postings"]
    assert (new.columns, new.indexes, new.clauses) == (old.columns, old.indexes, old.clauses)
    assert list(new.settings) == list(old.settings)
    assert new.settings == {**old.settings, "index_granularity": "2048"}


def test_the_take_back_file_appends_one_state_to_heads() -> None:
    files = content_migrate.migration_files()
    [step] = [f for f in files if f.name.endswith("_head_taken_back.sql")]
    before = content_schema.tables([f for f in files if f.name < step.name])
    after = content_schema.tables([f for f in files if f.name <= step.name])
    assert [name for name in after if after[name] != before[name]] == ["heads"]
    old, new = before["heads"], after["heads"]
    assert list(new.columns) == list(old.columns)
    assert {c: t for c, t in new.columns.items() if t != old.columns[c]} == {
        "state": old.columns["state"].removesuffix(")") + ", 'taken_back' = 6)"
    }
    assert (new.indexes, new.clauses, new.settings) == (old.indexes, old.clauses, old.settings)


def test_the_generator_folds_drops_and_retypes_and_skips_refusals(tmp_path: Path) -> None:
    a, b = tmp_path / "001_a.sql", tmp_path / "002_b.sql"
    a.write_text(
        "CREATE TABLE IF NOT EXISTS t\n(\n    `x` UInt8\n)\nENGINE = MergeTree\nORDER BY x\n"
        "SETTINGS index_granularity = 8;\n"
    )
    b.write_text(
        "SELECT throwIf(countIf(total_rows > 0) > 0, 't holds rows')\nFROM system.tables\n"
        "WHERE database = currentDatabase() AND name IN ('t');\n\n"
        "DROP TABLE IF EXISTS t;\n\n"
        "CREATE TABLE IF NOT EXISTS t\n(\n    `y` UInt16\n)\nENGINE = MergeTree\nORDER BY y\n"
        "SETTINGS index_granularity = 1024;\n"
    )
    assert content_schema.tables([a]).keys() == {"t"}
    found = content_schema.tables([a, b])
    assert list(found["t"].columns) == ["y"] and found["t"].settings["index_granularity"] == "1024"
    b.write_text("DROP TABLE IF EXISTS t;\n")
    assert content_schema.tables([a, b]) == {}
    b.write_text("CREATE MATERIALIZED VIEW IF NOT EXISTS v TO t\nAS SELECT x FROM s;\n")
    assert content_schema.tables([a, b]).keys() == {"t"}
    assert content_schema.views([a, b]) == {
        "v": "CREATE MATERIALIZED VIEW v TO t\nAS SELECT x FROM s;\n"
    }
    b.write_text("ALTER TABLE t MODIFY COLUMN `x` UInt16;\n")
    assert content_schema.tables([a, b])["t"].columns == {"x": "UInt16"}
    b.write_text("ALTER TABLE t ADD INDEX IF NOT EXISTS x_minmax x TYPE minmax GRANULARITY 1;\n")
    assert content_schema.tables([a, b])["t"].indexes == {"x_minmax": "x TYPE minmax GRANULARITY 1"}
    b.write_text("ALTER TABLE t MODIFY COLUMN `z` UInt16;\n")
    with pytest.raises(ValueError, match="no column z"):
        content_schema.tables([a, b])
    b.write_text("TRUNCATE TABLE t;\n")
    with pytest.raises(ValueError, match="does not fold"):
        content_schema.tables([a, b])


def test_the_generator_replaces_or_adds_a_tables_ttl(tmp_path: Path) -> None:
    a, b = tmp_path / "001_a.sql", tmp_path / "002_b.sql"
    a.write_text(
        "CREATE TABLE IF NOT EXISTS t\n(\n    `x` UInt8,\n    `d` DateTime\n)\n"
        "ENGINE = MergeTree\nORDER BY x\nTTL d + toIntervalDay(1)\n"
        "SETTINGS index_granularity = 8;\n"
        "CREATE TABLE IF NOT EXISTS u\n(\n    `d` DateTime\n)\nENGINE = MergeTree\nORDER BY d\n"
        "SETTINGS index_granularity = 8;\n"
    )
    b.write_text(
        "ALTER TABLE t MODIFY TTL d + toIntervalDay(2) DELETE WHERE x != 0\n"
        "SETTINGS materialize_ttl_after_modify = 0;\n"
        "ALTER TABLE u MODIFY TTL d + toIntervalDay(3);\n"
    )
    found = content_schema.tables([a, b])
    assert found["t"].clauses == [
        "ENGINE = MergeTree",
        "ORDER BY x",
        "TTL d + toIntervalDay(2) DELETE WHERE x != 0",
    ]
    assert found["t"].settings == {"index_granularity": "8"}
    assert found["u"].clauses == ["ENGINE = MergeTree", "ORDER BY d", "TTL d + toIntervalDay(3)"]
    b.write_text(
        "ALTER TABLE u MODIFY TTL d + toIntervalDay(4) SETTINGS materialize_ttl_after_modify = 0;\n"
    )
    assert content_schema.tables([a, b])["u"].clause("TTL") == "d + toIntervalDay(4)"
    # Another setting, on the TTL's line or the next, would change the table's settings.
    for gap in ("\n", " "):
        b.write_text(
            f"ALTER TABLE t MODIFY TTL d + toIntervalDay(2){gap}SETTINGS index_granularity = 4;\n"
        )
        with pytest.raises(ValueError, match="does not fold"):
            content_schema.tables([a, b])


def test_the_generator_replaces_a_modified_column_in_place(tmp_path: Path) -> None:
    a, b = tmp_path / "001_a.sql", tmp_path / "002_b.sql"
    a.write_text(
        "CREATE TABLE IF NOT EXISTS t\n(\n    `x` UInt8,\n    `y` UInt8\n)\nENGINE = MergeTree\n"
        "ORDER BY x\nSETTINGS index_granularity = 8;\n"
    )
    b.write_text(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS `z` UInt8 EPHEMERAL;\n"
        "ALTER TABLE t MODIFY COLUMN `x` UInt8 DEFAULT z;\n"
    )
    found = content_schema.tables([a, b])["t"]
    assert found.columns == {"x": "UInt8 DEFAULT z", "y": "UInt8", "z": "UInt8 EPHEMERAL"}
    # A column the table does not have is no modification.
    b.write_text("ALTER TABLE t MODIFY COLUMN `w` UInt8;\n")
    with pytest.raises(ValueError, match="no column w"):
        content_schema.tables([a, b])


@pytest.mark.parametrize(
    ("modify", "refusal"),
    [
        # ClickHouse keeps the default a type-only change does not name.
        ("`x` UInt16", "drops CODEC, DEFAULT"),
        # ...and the type a default-only change does not name.
        ("`x` DEFAULT 7", "names no type"),
        ("`x` UInt8 DEFAULT 5", "drops CODEC"),
        # A change of one part leaves the rest as it was, the type included.
        ("`x` REMOVE DEFAULT", "names no type"),
        ("`x` MODIFY SETTING max_compress_block_size = 1048576", "names no type"),
        ("`x` SETTINGS (max_compress_block_size = 1048576)", "names no type"),
        ("`x` STATISTICS(tdigest)", "names no type"),
        ("`x` UInt16 DEFAULT 5 CODEC(ZSTD(1)) AFTER `y`", "moves the column"),
        ("`x` UInt16 DEFAULT 5 CODEC(ZSTD(1)) FIRST", "moves the column"),
    ],
)
def test_the_generator_refuses_a_modified_column_it_cannot_restate_whole(
    tmp_path: Path, modify: str, refusal: str
) -> None:
    a, b = tmp_path / "001_a.sql", tmp_path / "002_b.sql"
    a.write_text(
        "CREATE TABLE IF NOT EXISTS t\n(\n    `x` UInt8 DEFAULT 5 CODEC(ZSTD(1)),\n"
        "    `y` UInt8\n)\nENGINE = MergeTree\nORDER BY y\nSETTINGS index_granularity = 8;\n"
    )
    b.write_text(f"ALTER TABLE t MODIFY COLUMN {modify};\n")
    with pytest.raises(ValueError, match=f"002_b.sql: t.x: a MODIFY COLUMN {refusal}"):
        content_schema.tables([a, b])
    # Restated whole, another kind of default included, it replaces the line.
    b.write_text("ALTER TABLE t MODIFY COLUMN `x` UInt16 MATERIALIZED y CODEC(ZSTD(3));\n")
    found = content_schema.tables([a, b])["t"]
    assert found.columns["x"] == "UInt16 MATERIALIZED y CODEC(ZSTD(3))"


@pytest.mark.parametrize(
    ("clause", "kind"),
    [
        ("STATISTICS(tdigest)", "STATISTICS"),
        ("SETTINGS (max_compress_block_size = 1048576)", "SETTINGS"),
    ],
)
def test_the_generator_keeps_a_column_s_statistics_and_settings(
    tmp_path: Path, clause: str, kind: str
) -> None:
    a, b = tmp_path / "001_a.sql", tmp_path / "002_b.sql"
    a.write_text(
        f"CREATE TABLE IF NOT EXISTS t\n(\n    `x` UInt8,\n    `y` UInt8 {clause}\n)\n"
        "ENGINE = MergeTree\nORDER BY x\nSETTINGS index_granularity = 8;\n"
    )
    # ClickHouse keeps the clause a type-only change does not name.
    b.write_text("ALTER TABLE t MODIFY COLUMN `y` UInt16;\n")
    with pytest.raises(ValueError, match=f"t.y: a MODIFY COLUMN drops {kind}"):
        content_schema.tables([a, b])
    b.write_text(f"ALTER TABLE t MODIFY COLUMN `y` UInt16 {clause};\n")
    assert content_schema.tables([a, b])["t"].columns["y"] == f"UInt16 {clause}"


def test_the_generator_reads_no_clause_in_a_string_literal(tmp_path: Path) -> None:
    a, b = tmp_path / "001_a.sql", tmp_path / "002_b.sql"
    a.write_text(
        "CREATE TABLE IF NOT EXISTS t\n(\n    `x` UInt8,\n    `y` UInt8 COMMENT 'TTL note'\n)\n"
        "ENGINE = MergeTree\nORDER BY x\nSETTINGS index_granularity = 8;\n"
    )
    b.write_text("ALTER TABLE t MODIFY COLUMN `y` UInt16 COMMENT 'kept AFTER x';\n")
    found = content_schema.tables([a, b])["t"]
    assert found.columns["y"] == "UInt16 COMMENT 'kept AFTER x'"


def test_codes_centres_bitmaps_counts_and_access() -> None:
    assert TABLES["vector_codes"].clause("ENGINE =") == "ReplacingMergeTree(ins_time)"
    assert _key("vector_codes") == (
        *("org_id", "ns_id", "model", "list"),
        *("doc_key", "content_version", "chunk"),
    )
    assert "group_index" in TABLES["vector_codes"].columns
    # An org list's code row: the code row's columns, and `summed` closing the key, so a
    # writer's row never replaces the one its generation's re-list placed.
    org = TABLES["vector_codes_org"]
    assert org.clause("ENGINE =") == "ReplacingMergeTree(ins_time)"
    assert _key("vector_codes_org") == (
        *("org_id", "model", "list", "ns_id"),
        *("doc_key", "content_version", "chunk", "summed"),
    )
    assert set(org.columns) == set(TABLES["vector_codes"].columns) | {"summed"}
    assert org.columns["summed"] == "UInt8 DEFAULT 0"
    assert _key("vector_centres") == ("org_id", "ns_id", "model", "generation", "level", "list")
    bitmaps = TABLES["access_principal_groups"]
    assert bitmaps.clause("ENGINE =") == "AggregatingMergeTree"
    assert _key("access_principal_groups") == ("org_id", "ns_id", "principal", "source")
    # A batch inserts a row's indexes as plain values, which `groups` folds into its state.
    assert bitmaps.columns["groups"] == (
        "AggregateFunction(groupBitmap, UInt32) DEFAULT arrayReduce('groupBitmapState', indexes)"
    )
    assert bitmaps.columns["indexes"] == "Array(UInt32) EPHEMERAL"
    assert bitmaps.columns["row_count"] == "SimpleAggregateFunction(sum, UInt64)"
    assert TABLES["term_df"].clause("ENGINE =") == "SummingMergeTree((chunks, postings))"
    # Counted by the postings' level.
    assert _key("term_df") == ("org_id", "ns_id", "term", "level")
    assert TABLES["term_df"].columns["level"] == TABLES["postings"].columns["level"]
    assert "bucket" not in TABLES["term_df"].columns
    assert _key("access_groups") == ("org_id", "ns_id", "access_group", "bucket")
    assert "group_index" in TABLES["access_groups"].columns
    assert TABLES["access_groups"].columns["namespace_wide"] == "UInt8 DEFAULT 0"
    assert _key("access_members") == ("org_id", "ns_id", "access_group", "principal")
    assert "source_id" in TABLES["access_members"].columns
    assert TABLES["access_members"].columns["fetch_only"] == "UInt8 DEFAULT 0"
    for name in ("vectors", "vector_codes", "vector_centres", "embed_queue"):
        assert "model" in _key(name), name


def test_term_changes_hold_each_hours_changed_terms_from_a_view_on_term_df() -> None:
    changes = TABLES["term_changes"]
    assert changes.clause("ENGINE =") == "ReplacingMergeTree"
    assert _key("term_changes") == ("org_id", "ns_id", "term")
    assert changes.columns == {
        "org_id": "UInt64",
        "ns_id": "UInt64",
        "term": "UInt64",
        "hour": "DateTime",
    }
    assert content_schema.views() == {
        "term_changes_mv": (
            "CREATE MATERIALIZED VIEW term_changes_mv TO term_changes\n"
            "AS SELECT org_id, ns_id, term, toStartOfHour(now()) AS hour FROM term_df;\n"
        )
    }


def test_every_table_a_view_reads_is_a_view_source_of_the_shard_inserts() -> None:
    """An insert into a table a view reads pins the view's deduplication
    (`shard_writes.insert`): a new view on another table adds it to `VIEW_SOURCES`."""
    found = [re.search(r"\bFROM\s+(\w+)", sql) for sql in content_schema.views().values()]
    assert found and all(found)
    assert shard_writes.VIEW_SOURCES == {m[1] for m in found if m} == {"term_df"}


def test_document_blobs_hold_an_original_in_parts() -> None:
    blobs = TABLES["document_blobs"]
    assert blobs.clause("ENGINE =") == "ReplacingMergeTree(created_at)"
    assert _key("document_blobs") == ("org_id", "ns_id", "sha256", "hold_no", "part")
    assert _setting("document_blobs", "index_granularity") == "128"
    assert blobs.columns["data"] == "String CODEC(ZSTD(3))"
    assert blobs.columns["part"] == blobs.columns["hold_no"] == "UInt32"
    # The cell's columns, with the namespace by id.
    cell = cell_columns("document_blobs")
    for column in ("sha256", "data", "size", "created_at"):
        assert blobs.columns[column] == cell[column], column


def test_a_documents_sync_entries_in_two_maps_are_two_rows() -> None:
    # The cell's `loom.cursor_entries` keys an entry by its cursor and map: an entry is the
    # hash of the document key alone, so a key without the map would fold one document's
    # entries of two maps into one row.
    assert _key("sync_entries") == (
        *("org_id", "ns_id", "source_id"),
        *("consumer", "scope", "map", "entry"),
    )


def test_the_pass_tables() -> None:
    assert _key("pass_marks") == ("org_id", "ns_id", "pass")
    assert "watermark" in TABLES["pass_marks"].columns
    waits = TABLES["hold_waits"]
    assert waits.clause("ENGINE =") == "ReplacingMergeTree(ins_time)"
    assert _key("hold_waits") == ("org_id", "ns_id", "hold", "erasure", "doc_key")
    assert waits.columns["done"].startswith("UInt8")
    assert not waits.clause("TTL")
    sets = TABLES["pass_sets"]
    assert sets.clause("ENGINE =") == "MergeTree"
    assert _key("pass_sets") == (
        *("org_id", "ns_id", "run", "kind"),
        *("doc_key", "content_version", "head_version"),
    )
    assert {"source_id", "entry"} <= set(sets.columns)
    assert "list" not in sets.columns
    assert sets.clause("PARTITION BY") == "run"
    # An abandoned run's keys expire; the restores' markers, partition 0, leave only with
    # their namespace's drop.
    assert sets.clause("TTL") == "toDateTime(ins_time) + toIntervalDay(30) DELETE WHERE run != 0"
    for name in ("hold_waits", "pass_sets"):
        own = set(TABLES[name].columns) - set(IDENTITY) - {"ins_time"}
        assert not [c for c in own if re.search(r"text|content$|_enc$|^enc$|by$|email", c)], name


def test_partitions_projections_and_skip_indexes() -> None:
    for name, table in TABLES.items():
        partition = table.clause("PARTITION BY")
        if name in PARTITIONED:
            assert partition == "ns_id % 64", name
        elif name in ORG_ORDERED:
            assert partition == "list % 64", name
        elif name == "pass_sets":
            assert partition == "run"
        elif name == "term_changes":
            assert partition == "hour"
        else:
            assert not partition, name
        assert "ins_time" not in partition and "source_id" not in partition, name
        assert not [line for line in table.clauses if "PROJECTION" in line.upper()], name
        for index, expression in table.indexes.items():
            used = set(re.findall(r"\w+", expression.split(" TYPE ")[0]))
            assert not [c for c in used if _sealed(c)], (name, index)


def test_discussion_turns_keep_speaker_keys_plain_and_seal_the_rest() -> None:
    turns = TABLES["discussion_turns"]
    assert turns.columns["speaker_keys"].startswith("Array(String)")
    assert turns.indexes["speaker_keys_bloom"].startswith("speaker_keys TYPE bloom_filter")
    # Keyed hashes already: a speaker preview finds the maps that name a person in SQL.
    assert turns.columns["person_keys"].startswith("Array(String)")
    assert turns.indexes["idx_person_keys"].startswith("person_keys TYPE bloom_filter")
    for column in (
        "topic",
        "participants",
        "participant_emails",
        "recording_link",
        "turn_speaker",
        "turn_permalink",
    ):
        assert column not in turns.columns, column
        assert f"{column}_enc" in turns.columns, column
    for name in ("document_parses", "document_anchors"):
        assert [c for c in TABLES[name].columns if _sealed(c)], name


def test_a_moved_table_keeps_the_cell_tables_columns() -> None:
    assert set(DROPPED) == {t for t in MOVED if f"loom.{t}" in label_scope.CARRYING_DERIVED}
    dropped = {c for cols in DROPPED.values() for c in cols}
    assert dropped == {*label_scope.DEPENDENT_COLUMNS, "withheld"}
    for name in MOVED:
        cell, shard = cell_columns(name), TABLES[name].columns
        kept = {c for c in cell if c in shard}
        sealed = {c for c in cell if c not in shard and f"{c}_enc" in shard}
        assert set(cell) - kept - sealed == DROPPED.get(name, set()), name
        assert {c: shard[c] for c in kept} == {c: cell[c] for c in kept}, name
        added = set(shard) - kept - MOVED_ADDS - {f"{c}_enc" for c in sealed}
        # A facet's text value is also held sealed beside its keyed HMAC in `value`.
        assert added == ({"value_enc"} if name.startswith("document_facet") else set()), name


def test_a_documents_rows_are_found_by_its_key_not_its_address() -> None:
    # A moved table whose key puts other columns ahead of `doc_key` indexes it, so a
    # by-document read or delete does not read the namespace's whole range.
    for name in MOVED:
        indexed = {e.split(" TYPE ")[0] for e in TABLES[name].indexes.values()}
        if _key(name)[2] != "doc_key":
            assert "doc_key" in indexed, name
        assert not {"source_uri", "owner_uri"} & indexed, name


def test_content_schema_is_generated() -> None:
    assert content_schema.TARGET.is_current(content_schema.render()), (
        f"run {content_schema.COMMAND}"
    )


# -- registries -------------------------------------------------------------------------


def _unregistered(names: set[str]) -> list[str]:
    rows = {s.table for s in census.CONTENT_SHARD_SUBSTRATES}
    return sorted(f"content.{n}" for n in names if f"content.{n}" not in rows)


def test_every_table_is_in_the_erasure_census() -> None:
    rows = {s.table: s for s in census.CONTENT_SHARD_SUBSTRATES}
    assert _unregistered(set(TABLES)) == []
    assert set(rows) == {f"content.{n}" for n in TABLES}
    assert len(rows) == len(census.CONTENT_SHARD_SUBSTRATES)
    for row in rows.values():
        assert row.pg_only and row.ns_pred and "ns_id = {ns_id:UInt64}" in row.ns_pred
        assert not row.session_step, row.table
    for name in ("heads", "discussion_turns"):
        assert rows[f"content.{name}"].speaker_step == "speaker.rewrite"
        assert census.PERSON_ID_TABLES[f"content.{name}"] == "speaker.rewrite"
    members = census.PERSON_ID_TABLES["loom.knowledge_group_members"]
    for name in ("access_members", "access_principal_groups"):
        assert census.PERSON_ID_TABLES[f"content.{name}"] == members
    # Derived from a document's text, with no person column: content, which no person
    # erasure step names.
    derived = ("vectors", "vector_codes", "vector_centres", "chunk_terms", "postings")
    for name in (*derived, "pair_postings"):
        assert f"content.{name}" in census.content_tables(), name
        assert f"content.{name}" not in census.PERSON_ID_TABLES, name
    assert {"content.hold_waits", "content.pass_sets"} <= set(census.CONTENT_NO_MEMORY_CONTENT)
    # A user's rows of a table keyed by version are counted by the versions of their heads,
    # a posting's by the first 8 bytes of their keys.
    for name in ("segments", "vectors", "vector_codes", "chunk_terms"):
        assert rows[f"content.{name}"].user_pred == census._OF_USER_HEADS, name
    for name in ("postings", "pair_postings"):
        assert rows[f"content.{name}"].user_pred == census._OF_USER_HEADS_KEY8, name
    assert census._OF_USER_HEADS_KEY8 == census._OF_USER_HEADS.replace(
        "(org_id, ns_id, doc_key, content_version) IN (SELECT org_id, ns_id, doc_key,",
        "(org_id, ns_id, doc_key8, content_version) IN (SELECT org_id, ns_id, "
        f"{postings_store.DOC_KEY8.format('doc_key')},",
    )
    # Every table's rows go with a namespace's drop, but the `dropped` placement row, which
    # keeps the ids from being issued again: no residue.
    assert {row.ns_step for row in rows.values()} == {census.CONTENT_DROP}
    assert [t for t, row in rows.items() if row.not_residue] == ["content.placement"]
    assert rows["content.placement"].not_residue == "state = 'dropped'"
    # Sealed originals, classified as the cell's.
    [cell_blobs] = [s for s in census._CENSUS if s.table == "loom.document_blobs"]
    assert rows["content.document_blobs"].user_pred == cell_blobs.user_pred
    assert rows["content.document_blobs"].speaker_step == cell_blobs.speaker_step
    assert "content.document_blobs" in census.content_tables()
    # A content table is a census row, and the cell's residue census never reads one.
    assert not {s.table for s in census._CENSUS} & set(rows)


def test_a_new_table_fails_until_classified() -> None:
    assert _unregistered({*TABLES, "planted"}) == ["content.planted"]


def test_the_label_registry_names_every_content_table() -> None:
    held = {
        t for t in census.content_tables() if t.startswith("content.")
    }  # the tables that hold content
    assert held == {f"content.{n}" for n in TABLES} - set(census.CONTENT_NO_MEMORY_CONTENT)
    assert label_scope.CONTENT_HEAD_TABLES == {"content.heads"}
    unlabelled = {t for t in label_scope.UNLABELLED_TABLES if t.startswith("content.")}
    assert unlabelled == held - label_scope.CONTENT_HEAD_TABLES
    assert not label_scope.CONTENT_HEAD_TABLES & set(label_scope.LABELLED_TABLES)


# -- the runner -------------------------------------------------------------------------


def _service(engine: str, hosts: int, pool: int, cloud: int = 0) -> dict[str, object]:
    return {"cloud": cloud, "engine": engine, "hosts": hosts, "pool": pool}


def test_the_pool_figure_is_the_writer_services_entries_less_the_merges_at_the_ceiling() -> None:
    assert content_migrate.free_entries(_service("Atomic", 0, 32)) == 26
    assert content_migrate.free_entries(_service("Atomic", 0, 3)) == 0
    statements = content_migrate.statements(
        "CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a SETTINGS "
        "number_of_free_entries_in_pool_to_lower_max_size_of_merge = "
        "{free_entries_to_lower_merges};\n",
        26,
    )
    assert statements == [
        "CREATE TABLE t (a UInt8) ENGINE = MergeTree ORDER BY a SETTINGS "
        "number_of_free_entries_in_pool_to_lower_max_size_of_merge = 26"
    ]


class _Shard:
    """A shard's tables by their figures ('' for none) and the statements sent to it."""

    def __init__(self, figures: dict[str, str]) -> None:
        self.figures = figures
        self.sent: list[str] = []

    async def query_all(self, sql: str, *args: object, **kwargs: object) -> list[dict[str, str]]:
        return [{"name": n, "figure": f} for n, f in self.figures.items()]

    async def execute(self, sql: str, *args: object, **kwargs: object) -> None:
        self.sent.append(sql)


async def test_every_run_sets_the_figure_again_where_it_differs() -> None:
    # Made on a pool of 32, then on a service of 4: the figure follows the service.
    shard: Any = _Shard({"heads": "26", "vectors": "26", "segments": "0", "_migrations": ""})
    assert await content_migrate.set_figure(shard, 0) == ["heads", "vectors"]
    figure = "number_of_free_entries_in_pool_to_lower_max_size_of_merge"
    assert shard.sent == [
        f"ALTER TABLE `heads` MODIFY SETTING {figure} = 0",
        f"ALTER TABLE `vectors` MODIFY SETTING {figure} = 0",
    ]
    current: Any = _Shard({"heads": "0"})
    assert await content_migrate.set_figure(current, 0) == []
    assert current.sent == []


def test_a_self_managed_replicated_database_is_refused() -> None:
    # Two shards of one replica each are two hosts.
    with pytest.raises(content_migrate.ContentShardReplicated, match="on 2 hosts"):
        content_migrate.refuse_replicated(_service("Replicated", 2, 16), "s")
    # One host, a database of another engine, and Cloud's services pass.
    for service in (
        _service("Replicated", 1, 16),
        _service("Atomic", 0, 16),
        _service("Shared", 3, 16),
        _service("Replicated", 3, 16, cloud=1),
    ):
        content_migrate.refuse_replicated(service, "s")
