-- `postings` at index granularity 2,048, where the lexical leg reads the same postings as
-- at 1,024 for less CPU (docs/architecture/content-shards.md#partitions-and-parts), with
-- the lexical layout's columns, key and other settings. ClickHouse changes no table's
-- granularity, so the file makes `postings` again, and refuses first, on a shard where it
-- holds a row, rather than drop it: the page's schema section has the step that keeps
-- its rows.
SELECT throwIf(countIf(total_rows > 0) > 0, 'postings hold rows, which this file does not carry over: copy them aside first (docs/architecture/content-shards.md#the-schema)')
FROM system.tables
WHERE database = currentDatabase() AND name IN ('postings');

DROP TABLE IF EXISTS postings;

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
SETTINGS index_granularity = 2048, min_compress_block_size = 4096, max_compress_block_size = 4096, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 137438953472, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};
