-- Each chunk version's code row under its org's IVF list
-- (docs/architecture/content-shards.md#org-lists), which whole-org searches scan: the
-- columns of `vector_codes`, with the org list in place of the namespace's and `summed` set
-- on a row its generation's re-list placed, which the org's sums on the cell hold. Ordered
-- by the org and its list first, so a probed list is one range of each part across the
-- org's namespaces on the shard, and partitioned by the list's low bits, so a list lives in
-- one of 64 partitions and a probe opens that one's parts alone. `summed` closes the key: a
-- writer's row of the same chunk in the same list, which the sums do not hold, never
-- replaces the re-list's. A statement that names versions (the masking pass's delete and
-- reads, a re-list's or a move's deletes) knows their content versions and not their lists:
-- the set index on `content_version` keeps it to the granules that hold them. Filled only
-- under the Postgres authority, for an org that holds a set.
CREATE TABLE IF NOT EXISTS vector_codes_org
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `model` LowCardinality(String),
    `list` UInt32,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `chunk` UInt32,
    `code` Array(UInt64),
    `group_index` UInt32,
    `summed` UInt8 DEFAULT 0,
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX version content_version TYPE set(0) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(ins_time)
PARTITION BY list % 64
ORDER BY (org_id, model, list, ns_id, doc_key, content_version, chunk, summed)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};
