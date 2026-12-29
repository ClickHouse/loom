-- `embed_queue` keyed by when each row was queued after its org
-- (docs/architecture/content-shards.md#the-embedding-drain): the drain finds the next org
-- with queued chunks as the first row past the one before, and reads an org's chunks newest
-- first by reading the key backwards from where its last read stopped, so a read costs the
-- rows it returns however long the queue is. A chunk's rows under the models it waits for
-- share one time and sit side by side. ClickHouse changes no table's key, so the file makes
-- `embed_queue` again, and refuses first, on a shard where it holds a row, rather than drop
-- it: the page's schema section has the step that keeps its rows. The refusal counts the
-- table's rows, not `system.tables.total_rows`, which still counts the rows a drained
-- queue's lightweight deletes hid until a merge drops them.
--
-- The new table first, which changes nothing where the old one is: a run cut after the drop
-- runs the file again from the top, and its refusal then counts this empty table.
CREATE TABLE IF NOT EXISTS embed_queue
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `chunk` UInt32,
    `model` LowCardinality(String),
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree
ORDER BY (org_id, ins_time, ns_id, doc_key, content_version, chunk, model)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

SELECT throwIf(count() > 0, 'embed_queue holds rows, which this file does not carry over: move them aside first (docs/architecture/content-shards.md#the-schema)')
FROM embed_queue;

DROP TABLE IF EXISTS embed_queue;

-- One row per chunk version waiting for a vector under a model; `ins_time` is when it was
-- queued, which the writer sets, so a replay of its batch inserts the same row.
CREATE TABLE IF NOT EXISTS embed_queue
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `chunk` UInt32,
    `model` LowCardinality(String),
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree
ORDER BY (org_id, ins_time, ns_id, doc_key, content_version, chunk, model)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};
