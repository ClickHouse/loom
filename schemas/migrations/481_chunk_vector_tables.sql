-- Three more graph tables of the document vector index (docs/architecture/clickhouse.md).
--
-- Each takes the definition of loom.chunk_vectors, retention columns included, so a
-- staging partition moves into any of them with `REPLACE PARTITION`: one partition key,
-- so one partition id in every table. A namespace's index is placed in one table when its
-- build first begins and stays there (server/core/vectors/index/placement.py): spreading
-- the namespaces bounds each table's active parts below `vector_index_part_budget`.
--
-- The index's dimension and quantization are written here for a 3,072-wide vector, as in
-- 154_chunk_vectors.sql: the runner renders them for the width this deployment stores
-- (server/core/schema/vector_index_ddl.py), and this file stays as it is. Retention gives
-- each table the TTL of loom.chunks, as it does loom.chunk_vectors.
--
-- This file's number is the placement's fleet gate (`IndexSpec.tables_migration`): no
-- index is placed in these tables until every live process runs it, since a process
-- below it reads, writes and erases loom.chunk_vectors alone.
CREATE TABLE IF NOT EXISTS loom.chunk_vectors_2
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `source_uri` String,
    `chunk_idx` UInt32,
    `doc_version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    `created_at` DateTime DEFAULT now(),
    `retention_days` UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days` UInt16 DEFAULT 0,
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model)
ORDER BY (org, namespace, embedding_model, source_uri, chunk_idx, doc_version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000,
         materialize_ttl_recalculate_only = 1;

CREATE TABLE IF NOT EXISTS loom.chunk_vectors_3
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `source_uri` String,
    `chunk_idx` UInt32,
    `doc_version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    `created_at` DateTime DEFAULT now(),
    `retention_days` UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days` UInt16 DEFAULT 0,
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model)
ORDER BY (org, namespace, embedding_model, source_uri, chunk_idx, doc_version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000,
         materialize_ttl_recalculate_only = 1;

CREATE TABLE IF NOT EXISTS loom.chunk_vectors_4
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `source_uri` String,
    `chunk_idx` UInt32,
    `doc_version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    `created_at` DateTime DEFAULT now(),
    `retention_days` UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days` UInt16 DEFAULT 0,
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model)
ORDER BY (org, namespace, embedding_model, source_uri, chunk_idx, doc_version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000,
         materialize_ttl_recalculate_only = 1;
