-- The content shard's own tables (docs/architecture/content-shards.md). Every key leads
-- with the directory's numeric (org_id, ns_id), except those of `segments` and `vectors`,
-- which put the content version ahead of them. Every row carries the identity tuple and
-- `ins_time`, except the rows derived from a document's text or access (postings, term_df,
-- vectors, vector_codes, vector_centres, access_principal_groups), which carry only their
-- ids; postings and term_df carry no `ins_time` either.
--
-- Every table keeps a loaded part's primary index in memory (`primary_key_lazy_load = 0`)
-- and loads marks as reads need them. Merges stop at 4 GiB (heads at 8 GiB), and the
-- runner fills in `{free_entries_to_lower_merges}`, the member's merge pool entries less
-- the merges the cache's headroom holds at the ceiling, so that few merges run at the
-- ceiling at once.

-- One row per (document, content version), versioned by `head_version` (epoch << 32 |
-- batch). Compact parts at granularity 256 with 4 KiB blocks: a key's check reads one
-- range in each part, and the 8 GiB ceiling keeps a partition to a few big parts. A merge
-- writes its part through the inserting member's cache, as for `vectors`. Deletes write
-- patch parts. `doc_key` is the first 16 bytes of the SHA-256 of the source address;
-- `wrapped_key` is the document key wrapped by the source key numbered `key_no`; `enc`
-- holds the sealed metadata, the hidden spans among it. `hidden_visible` and
-- `hidden_reviewed` hold passage ids (the first 8 bytes of the SHA-256 of a passage);
-- `erased_hashes` the revision and content hashes an erased head keeps as evidence.
CREATE TABLE IF NOT EXISTS heads
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `head_version` UInt64,
    `state` Enum8('live' = 1, 'superseded' = 2, 'deleted' = 3, 'withdrawn' = 4, 'erased' = 5),
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `writer_bucket` UInt16,
    `source_uri` String,
    `source_link` String DEFAULT '',
    `source_id` UUID DEFAULT toUUID('00000000-0000-0000-0000-000000000000'),
    `access_group` FixedString(16),
    `title` String DEFAULT '',
    `tags` Array(LowCardinality(String)) DEFAULT [],
    `revision` UInt64 DEFAULT 0,
    `content_sha256` String DEFAULT '',
    `erased_hashes` Array(String) DEFAULT [],
    `wrapped_key` String DEFAULT '',
    `key_no` UInt16 DEFAULT 0,
    `enc` String DEFAULT '',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `author_kind` LowCardinality(String) DEFAULT '',
    `hidden_checked` UInt8 DEFAULT 0,
    `hidden_visible` Array(UInt64) DEFAULT [],
    `hidden_reviewed` Array(UInt64) DEFAULT [],
    `hidden_visible_by` String DEFAULT '',
    `hidden_visible_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `published_by` String DEFAULT '',
    `protected_by` String DEFAULT '',
    `protected_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `protected_channel` LowCardinality(String) DEFAULT '',
    `retention_days` UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days` UInt16 DEFAULT 0,
    `input_namespaces` Array(String) DEFAULT [],
    `label_set_id` UInt64 DEFAULT 0,
    `reach_removed` Array(String) DEFAULT [],
    `derived_from_run` String DEFAULT '',
    `ins_time` DateTime64(3) DEFAULT now64(3),
    INDEX ins_time_minmax ins_time TYPE minmax GRANULARITY 1
)
ENGINE = ReplacingMergeTree(head_version)
PARTITION BY ns_id % 64
ORDER BY (org_id, ns_id, doc_key, content_version)
SETTINGS index_granularity = 256, min_compress_block_size = 4096, max_compress_block_size = 4096, min_bytes_for_wide_part = 1099511627776, enable_block_number_column = 1, enable_block_offset_column = 1, merge_max_bytes_to_prewarm_cache = 8589934592, merge_total_max_bytes_to_prewarm_cache = 51539607552, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 8589934592, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- The sealed text of each chunk version (`enc`), with the chunk's plain hidden flag, the
-- id of the passage it holds (0 for none) and why its original hid it. The key leads with
-- the content version, as `vectors`' does: a version's segments are written once by its
-- batch, so a merged part holds a run of versions and a key falls in the range of about
-- one part; every statement names the versions it reads or deletes.
CREATE TABLE IF NOT EXISTS segments
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `chunk` UInt32,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `enc` String,
    `hidden` UInt8 DEFAULT 0,
    `hidden_passage` UInt64 DEFAULT 0,
    `hidden_reason` LowCardinality(String) DEFAULT '',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
PARTITION BY ns_id % 64
ORDER BY (content_version, org_id, ns_id, doc_key, chunk)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- The vector of record of each chunk version under a model, plaintext, since ClickHouse
-- computes its distances: the int8 vector, its scale, and the embedding input's HMAC
-- under the document key, which only the document's writer can match. The key leads with
-- the content version, which rises with the batches that write it, so a merged part holds
-- a run of versions and a key falls in the range of about one part; every statement names
-- the versions it reads or deletes. Compact parts at granularity 8, so rescoring a
-- candidate reads one 8-row granule's range in a part, and deletes write patch parts. A
-- merge writes its part through the inserting member's cache up to the merge ceiling, and
-- up to six such merges at once.
CREATE TABLE IF NOT EXISTS vectors
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `chunk` UInt32,
    `model` LowCardinality(String),
    `vector` Array(Int8),
    `scale` Float32,
    `input_hmac` FixedString(32),
    `hidden` UInt8 DEFAULT 0,
    `hidden_passage` UInt64 DEFAULT 0,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
PARTITION BY ns_id % 64
ORDER BY (content_version, org_id, ns_id, doc_key, chunk, model)
SETTINGS index_granularity = 8, min_bytes_for_wide_part = 1099511627776, enable_block_number_column = 1, enable_block_offset_column = 1, merge_max_bytes_to_prewarm_cache = 4294967296, merge_total_max_bytes_to_prewarm_cache = 25769803776, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- What a search scans: per chunk version its 1,024 sign bits as sixteen 64-bit words, its
-- version's access-group index and its IVF list, whose top 8 bits are the centres'
-- generation, so one list's rows are a few contiguous granules. A row inserted again with
-- a newer `ins_time` replaces the older one.
CREATE TABLE IF NOT EXISTS vector_codes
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
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ins_time)
PARTITION BY ns_id % 64
ORDER BY (org_id, ns_id, model, list, doc_key, content_version, chunk)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- Per (namespace, model, generation) the namespace's IVF centres on the shard, int8 with
-- their scale under a coarse level, and a row with `complete = 1` once the generation is
-- complete. A training adds a generation and deletes the one before once the new one is
-- complete; a search that meets two rows of one key reads the newer.
CREATE TABLE IF NOT EXISTS vector_centres
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `model` LowCardinality(String),
    `generation` UInt8,
    `level` UInt8,
    `list` UInt32,
    `centre` Array(Int8),
    `scale` Float32,
    `complete` UInt8 DEFAULT 0,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
ORDER BY (org_id, ns_id, model, generation, level, list)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- Per (namespace, principal, source) a bitmap of the dense indexes of the access groups
-- that name the principal, with the code rows inserted under them. The principal of all
-- zero bytes holds a source's namespace-wide groups, and the one of all 0xFF bytes every
-- group the source interned. `ins_time` keeps the newest insert of the rows it folds.
CREATE TABLE IF NOT EXISTS access_principal_groups
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `principal` FixedString(16),
    `source` UUID,
    `groups` AggregateFunction(groupBitmap, UInt32),
    `row_count` SimpleAggregateFunction(sum, UInt64),
    `ins_time` SimpleAggregateFunction(max, DateTime64(3)) DEFAULT now64(3)
)
ENGINE = AggregatingMergeTree
PARTITION BY ns_id % 64
ORDER BY (org_id, ns_id, principal, source)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- Term postings by the 64-bit hash of the normalised term and impact bucket: the chunk's
-- term count and length, its version's access-group index, so the lexical leg filters
-- while it scans, and its plain hidden flag and passage id.
CREATE TABLE IF NOT EXISTS postings
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `term` UInt64,
    `bucket` UInt8,
    `doc_key` FixedString(16),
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
ORDER BY (org_id, ns_id, term, bucket, doc_key, content_version, chunk)
SETTINGS index_granularity = 1024, min_compress_block_size = 4096, max_compress_block_size = 4096, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- Signed counts per (term, impact bucket): `chunks`, the chunks of namespace-wide
-- documents with no hidden passage, summed over buckets for BM25; `postings`, every
-- posting, which only sizes the lexical read.
CREATE TABLE IF NOT EXISTS term_df
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `term` UInt64,
    `bucket` UInt8,
    `chunks` Int64,
    `postings` Int64
)
ENGINE = SummingMergeTree((chunks, postings))
ORDER BY (org_id, ns_id, term, bucket)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- An interned access list, one row per (group, writer bucket) with that bucket's dense
-- index for the group. `access_group` is 128 bits of SHA-256 over (ns_id, source, the
-- list's canonical form), which `access_json` holds.
CREATE TABLE IF NOT EXISTS access_groups
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `access_group` FixedString(16),
    `bucket` UInt16,
    `group_index` UInt32,
    `source_id` UUID,
    `access_json` String DEFAULT '',
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ins_time)
ORDER BY (org_id, ns_id, access_group, bucket)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- An access group's principals, each 128 bits of SHA-256 over its canonical key, with the
-- group's source, so a group name seen in one source never narrows to another's.
CREATE TABLE IF NOT EXISTS access_members
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `access_group` FixedString(16),
    `principal` FixedString(16),
    `source_id` UUID,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ins_time)
ORDER BY (org_id, ns_id, access_group, principal)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- A source's per-document sync state, one row an entry, with the columns of the cell's
-- `loom.cursor_entries`: `entry` is the hex SHA-256 of the entry's JSON key, `member` its
-- JSON member text. The key holds the cell's (consumer, scope, map) too: one document's
-- entry in two maps is two rows.
CREATE TABLE IF NOT EXISTS sync_entries
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `source_id` UUID,
    `entry` String,
    `consumer` String,
    `scope` String,
    `map` String,
    `member` String,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ins_time)
ORDER BY (org_id, ns_id, source_id, consumer, scope, map, entry)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- One row per chunk version waiting for a vector under a model; `ins_time` is when it was
-- queued.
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
ENGINE = ReplacingMergeTree(ins_time)
ORDER BY (org_id, ns_id, doc_key, content_version, chunk, model)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- A namespace's usage per hour and metric.
CREATE TABLE IF NOT EXISTS metering
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `hour` DateTime,
    `metric` LowCardinality(String),
    `value` Int64,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = SummingMergeTree(value)
ORDER BY (org_id, ns_id, hour, metric)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- One row per (namespace, writer bucket, epoch): a writer that takes a bucket's lease
-- starts the epoch above the highest one here.
CREATE TABLE IF NOT EXISTS writer_epochs
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `writer_bucket` UInt16,
    `epoch` UInt32,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
ORDER BY (org_id, ns_id, writer_bucket, epoch)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- A held version's document key, wrapped under the key of hold `hold_no`.
CREATE TABLE IF NOT EXISTS held_keys
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `hold_no` UInt32,
    `wrapped_key` String,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ins_time)
ORDER BY (org_id, ns_id, doc_key, content_version, hold_no)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- An original's sealed bytes, one row a part of at most 64 MiB, so an original above that
-- (a held recording) is consecutive parts read back in `part` order. An upload is sealed
-- under its namespace's source-0 sealing subkey (`hold_no` 0), and a connector original a
-- hold fetched under that hold's key. `sha256` is the hex SHA-256 of the whole original,
-- and `size` its length in bytes.
CREATE TABLE IF NOT EXISTS document_blobs
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `sha256` FixedString(64),
    `hold_no` UInt32,
    `part` UInt32,
    `data` String CODEC(ZSTD(3)),
    `size` UInt64,
    `created_at` DateTime64(3) DEFAULT now64(3),
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(created_at)
PARTITION BY ns_id % 64
ORDER BY (org_id, ns_id, sha256, hold_no, part)
SETTINGS index_granularity = 128, non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- Per namespace and pass: the masking and compaction passes' `ins_time` watermarks, the
-- daily recount's mark, a running training's mark with the masking watermark read just
-- after it was written, and a raised probe count (`probes`). A newer row with
-- `cleared = 1` clears a mark.
CREATE TABLE IF NOT EXISTS pass_marks
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `pass` LowCardinality(String),
    `watermark` DateTime64(3) DEFAULT toDateTime64(0, 3),
    `probes` UInt32 DEFAULT 0,
    `cleared` UInt8 DEFAULT 0,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ins_time)
ORDER BY (org_id, ns_id, pass)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- One row per (hold, erasure, document) a step skipped because the hold kept the
-- document, ids only. Its done version is a newer row with `done = 1`; the compaction pass
-- deletes every version of a key by key 90 days after it finished, never by TTL, which
-- could leave an older waiting version for FINAL.
CREATE TABLE IF NOT EXISTS hold_waits
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `hold` UInt32,
    `erasure` UUID,
    `doc_key` FixedString(16),
    `done` UInt8 DEFAULT 0,
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ins_time)
ORDER BY (org_id, ns_id, hold, erasure, doc_key)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- The keys a pass run's deletes name, ids only: a version, a head row below the newest
-- one (`head_version`) or a sync entry (`source_id`, `entry`), by `kind`. A finished
-- run's partition is dropped; the TTL removes the rows of a run that was abandoned.
CREATE TABLE IF NOT EXISTS pass_sets
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `run` UInt64,
    `kind` LowCardinality(String),
    `doc_key` FixedString(16),
    `content_version` UInt64,
    `head_version` UInt64 DEFAULT 0,
    `source_id` UUID DEFAULT toUUID('00000000-0000-0000-0000-000000000000'),
    `entry` String DEFAULT '',
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
PARTITION BY run
ORDER BY (org_id, ns_id, run, kind, doc_key, content_version, head_version)
TTL toDateTime(ins_time) + toIntervalDay(30)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

-- The `placement` table keeps its primary index in memory and merges under the ceilings,
-- as the others do, and carries the identity tuple.
ALTER TABLE placement ADD COLUMN IF NOT EXISTS `agent` LowCardinality(String) DEFAULT '-';
ALTER TABLE placement ADD COLUMN IF NOT EXISTS `user_id` String DEFAULT '-';
ALTER TABLE placement ADD COLUMN IF NOT EXISTS `session_id` String DEFAULT '-';
ALTER TABLE placement MODIFY SETTING primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};
