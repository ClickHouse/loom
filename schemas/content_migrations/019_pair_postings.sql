-- Each chunk's kept-term pairs, two adjacent words the postings keep joined by a space, the
-- lexical leg's second source of candidates: `postings`' columns, key, partition and
-- settings, a row a distinct pair with the pair's term id, impact level and count
-- (docs/architecture/content-shards.md#postings-and-term-counts). Granularity 256, where
-- `postings` take 2,048: a pair is read to a limit of a few thousand rows a namespace, and
-- the rows of a granule past that limit are read for nothing. Merges stop at 128 GiB, as
-- `postings`' do, so a full shard's partition keeps to about 19 parts.
CREATE TABLE IF NOT EXISTS pair_postings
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
SETTINGS index_granularity = 256, min_compress_block_size = 4096, max_compress_block_size = 4096, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 137438953472, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};
