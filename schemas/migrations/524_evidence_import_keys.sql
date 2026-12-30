-- A user-bound restore replaces only that user's earlier copy. Rows without a
-- bound importer keep the empty suffix, including writes from an older build.
-- Imported links also distinguish edits. The empty branch keeps a previous
-- link and its tombstone together even if their content hashes differ.
-- Run scripts/ops/table_rebuild.py on each populated table after the columns
-- are present. An empty install and Lite apply the targets at boot.
-- loom: rebuild-if-empty memory_chunks
-- loom: rebuild-if-empty memory_chunk_sources

CREATE TABLE loom.memory_chunks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String,
    `run_id` String DEFAULT '-',
    `chunk_index` UInt32,
    `content_sha256` FixedString(64),
    `content` String CODEC(ZSTD(3)),
    `embedding` Array(BFloat16) CODEC(NONE),
    `embedding_model` LowCardinality(String),
    `embedding_dim` UInt16 DEFAULT 0,
    `parent_memory_key` String DEFAULT '',
    `created_at` DateTime DEFAULT now(),
    `tombstoned_at` Nullable(DateTime),
    `line_start` UInt32 DEFAULT 0,
    `line_end` UInt32 DEFAULT 0,
    `modality` LowCardinality(String) DEFAULT '',
    `caption` String DEFAULT '',
    `source_url` String DEFAULT '',
    `source_local_path` String DEFAULT '',
    `label_set_id` UInt64 DEFAULT 0,
    `reach_removed` Array(String) DEFAULT [],
    `source_class` LowCardinality(String) DEFAULT '',
    `import_user_id` String DEFAULT ''
)
ENGINE = ReplacingMergeTree(created_at)
PARTITION BY toYYYYMM(created_at)
ORDER BY (org, namespace, session_id, chunk_index, content_sha256, import_user_id)
SETTINGS index_granularity = 256, min_bytes_for_wide_part = 134217728, non_replicated_deduplication_window = 1000;

CREATE TABLE loom.memory_chunk_sources
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '',
    `session_id` String,
    `chunk_index` UInt32,
    `content_sha256` FixedString(64),
    `memory_key` String DEFAULT '',
    `evidence_id` Nullable(UUID),
    `line_start` UInt32 DEFAULT 0,
    `line_end` UInt32 DEFAULT 0,
    `created_at` DateTime DEFAULT now(),
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `import_user_id` String DEFAULT ''
)
ENGINE = ReplacingMergeTree(created_at)
PARTITION BY toYYYYMM(created_at)
ORDER BY (org, namespace, session_id, chunk_index, memory_key, evidence_id, import_user_id, if(empty(import_user_id), '', toString(content_sha256)))
SETTINGS index_granularity = 8192, allow_nullable_key = 1, non_replicated_deduplication_window = 1000;
