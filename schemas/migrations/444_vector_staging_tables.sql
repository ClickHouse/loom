-- The staging tables of the graph index builds (server/core/vectors/index/build.py). A
-- build fills a namespace's partitions here, waits for their merges, materializes the
-- graphs on the parts, checks their recall against an exact scan, moves the parts into
-- the graph table with `REPLACE PARTITION`, then drops its partitions here. No search
-- reads these tables, and no build mutation runs on a graph table a search reads.
--
-- Each repeats its graph table's columns, in their order, its sort key, partition key and
-- index, as `REPLACE PARTITION` requires: a later column on a graph table joins its
-- staging table in the same migration (tests/unit/test_vector_staging_structure.py). Only
-- the settings differ: merges leave the graph out, and a partition that takes no insert
-- for a minute is merged into one part, so a build waits across passes instead of sending
-- `OPTIMIZE` inside one. The runner renders the index's dimension and quantization for
-- the deployment, as for the graph tables (server/core/schema/vector_index_ddl.py).
--
-- This file's number is the build's fleet gate (`IndexSpec.staging_migration`): no build
-- advances until every live process runs it.
CREATE TABLE IF NOT EXISTS loom.chunk_vectors_staging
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
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model)
ORDER BY (org, namespace, embedding_model, source_uri, chunk_idx, doc_version)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.memory_vectors_staging
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String,
    `session_id` String,
    `scope` Enum8('private' = 1, 'shared' = 2),
    `embedding_model` LowCardinality(String),
    `memory_key` String,
    `version` UInt64,
    `created_at` DateTime,
    `embedding` Array(BFloat16) CODEC(NONE),
    `retention_days` UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days` UInt16 DEFAULT 0,
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, scope)
ORDER BY (org, namespace, embedding_model, scope, agent, user_id, session_id, memory_key, version)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;
