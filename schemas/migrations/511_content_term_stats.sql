-- The term statistics of each content slice, a namespace's rows on one shard
-- (docs/architecture/content-shards.md#term-statistics): per (org_id, term, ns_id, shard),
-- the term's counted chunks, its postings and its crossings (level, postings in the levels
-- before it, postings in it), as the shard's `term_df` sums them. Term 0 is the slice's
-- corpus row, written in every insert that writes the slice's terms, so its `refreshed` is
-- the slice's stamp. A term the slice no longer counts is written as deleted, which `FINAL`
-- leaves out. The lexical leg's planner reads a scope's rows here, never a shard's
-- `term_df`. Term ids and counts only: a namespace's erasure and its org's deletion take
-- its rows. Only content shards feed it, so under ClickHouse alone it stays empty.
CREATE TABLE IF NOT EXISTS loom.content_term_stats
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `org_id` UInt64,
    `term` UInt64,
    `ns_id` UInt64,
    `shard` UInt64,
    `chunks` Int64,
    `postings` Int64,
    `crossings` Array(Tuple(UInt16, Int64, Int64)),
    `refreshed` DateTime64(3) DEFAULT now64(3),
    `is_deleted` UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(refreshed, is_deleted)
ORDER BY (org_id, term, ns_id, shard)
SETTINGS non_replicated_deduplication_window = 1000;
