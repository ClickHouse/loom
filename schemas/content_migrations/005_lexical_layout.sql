-- The lexical leg's layout (docs/architecture/content-shards.md#postings-and-term-counts):
-- `postings` sort a term's postings by a 10-bit impact level, 0 the heaviest, and name a
-- chunk by the first 8 bytes of its document key; `term_df` counts by the same level; and
-- `chunk_terms` holds each chunk version's terms for completion. ClickHouse retypes no
-- sort-key column, so the file makes `postings` and `term_df` again, and refuses first, on
-- a shard where either holds a row, rather than drop it.
SELECT throwIf(countIf(total_rows > 0) > 0, 'postings or term_df hold rows, which this layout does not carry over')
FROM system.tables
WHERE database = currentDatabase() AND name IN ('postings', 'term_df');

DROP TABLE IF EXISTS postings;

DROP TABLE IF EXISTS term_df;

-- Term postings by the 64-bit hash of the normalised term and impact level, then by
-- `doc_key8`: the first 8 bytes of the 16-byte document key, big-endian, so its order is
-- the full key's, and a table keyed by the full key reads a posting's document as the range
-- of keys that start with them. A posting carries the chunk's term count and length, its
-- version's access-group index, so the lexical leg filters while it scans, and its plain
-- hidden flag and passage id. Merges stop at 128 GiB, so a full shard's partition keeps to
-- about 16 parts: a term's read is a range in every part.
CREATE TABLE IF NOT EXISTS postings
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `term` UInt64,
    `level` UInt16,
    `doc_key8` UInt64,
    `content_version` UInt64,
    `chunk` UInt32,
    `term_count` UInt16,
    `chunk_length` UInt32,
    `group_index` UInt32,
    `hidden` UInt8 DEFAULT 0,
    `hidden_passage` UInt64 DEFAULT 0
)
ENGINE = MergeTree
PARTITION BY ns_id % 64
ORDER BY (org_id, ns_id, term, level, doc_key8, content_version, chunk)
SETTINGS index_granularity = 1024, min_compress_block_size = 4096, max_compress_block_size = 4096, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 137438953472, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- Signed counts per (term, impact level): `chunks`, the chunks of namespace-wide documents
-- with no hidden passage, summed over levels for BM25; `postings`, every posting, which
-- only sizes the lexical read.
CREATE TABLE IF NOT EXISTS term_df
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `term` UInt64,
    `level` UInt16,
    `chunks` Int64,
    `postings` Int64
)
ENGINE = SummingMergeTree((chunks, postings))
ORDER BY (org_id, ns_id, term, level)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- Each chunk version's terms, which completion scores a candidate's other query terms from:
-- the low 32 bits of each term id (`terms`), the term's count in the chunk at the same
-- position (`tfs`) and the chunk's length. Keyed, partitioned and written as `vectors` is,
-- compact parts at its granularity: a candidate's read is one range of a small granule, and
-- a version's rows go with it.
CREATE TABLE IF NOT EXISTS chunk_terms
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `chunk` UInt32,
    `terms` Array(UInt32),
    `tfs` Array(UInt16),
    `chunk_length` UInt32,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
PARTITION BY ns_id % 64
ORDER BY (content_version, org_id, ns_id, doc_key, chunk)
SETTINGS index_granularity = 8, min_bytes_for_wide_part = 1099511627776, enable_block_number_column = 1, enable_block_offset_column = 1, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};
