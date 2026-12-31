-- The narrow coded copies of memory vectors that the `ivf` method reads
-- (docs/architecture/clickhouse.md, "The memory coded copies").
--
-- loom.memory_ivf holds a row per version of a loom.memory_embeddings row of a namespace
-- whose memory search method is `ivf`: the identity, the scope, the key, the version and a
-- vector, the value vector (`leg` 'value') or the key vector (`leg` 'key'), with the
-- source row's `created_at` and retention stamps, so a row expires with its source.
-- loom.memory_chunk_ivf holds a row per version of a loom.memory_chunks row of such a
-- namespace: the identity, the chunk's key and its `created_at`, the version of its row.
-- loom.memory_chunks keeps no retention window, and neither does its copy: a row leaves
-- with its namespace, an erasure or the copy's own housekeeping.
--
-- A search reads the rows of the clusters nearest the query for the keys they propose,
-- then ranks those keys' live heads in the source table: a revised memory's old row stays
-- in its old cluster until the build deletes it by key, and no read serves it.
--
-- The vector columns are declared plain: the runner adds the Quantized codec where the
-- server has it (server/core/schema/vector_codec_ddl.py), so a read scans codes first.
-- `cid` and `band` place a row as in loom.chunk_ivf: `cid` 0 is the fresh tier, and a
-- namespace with no band shares one of 64 partitions with every other one. No writer
-- sends `part_key`. `set_id` is 0. The sort key leads with the tenant prefix every
-- statement carries, then the cluster, so a read of a probe set is a list of key ranges.
--
-- This file's number is the copies' gate (`MEMORY_COPY_MIGRATION`): a scope takes `ivf`,
-- and a write sends a copy row, only once every live process runs it.
CREATE TABLE IF NOT EXISTS loom.memory_ivf
(
    `org`                LowCardinality(String),
    `namespace`          LowCardinality(String),
    `embedding_model`    LowCardinality(String),
    `scope`              Enum8('private' = 1, 'shared' = 2),
    `set_id`             UInt64 DEFAULT 0,
    `cid`                UInt32 DEFAULT 0,
    `band`               UInt32 DEFAULT 0,
    `part_key`           UInt32 DEFAULT if(band = 0, cityHash64(org, namespace) % 64, band + cid % 8),
    `leg`                Enum8('value' = 1, 'key' = 2) DEFAULT 'value',
    `agent`              LowCardinality(String),
    `user_id`            String,
    `session_id`         String,
    `memory_key`         String,
    `version`            UInt64,
    `embedding`          Array(BFloat16),
    `created_at`         DateTime,
    `retention_days`     UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days`          UInt16 DEFAULT 0,
    INDEX user_bloom user_id TYPE bloom_filter GRANULARITY 1
)
ENGINE = MergeTree
PARTITION BY part_key
ORDER BY (org, namespace, embedding_model, scope, set_id, cid, leg, agent, user_id, session_id, memory_key, version)
SETTINGS index_granularity = 256, materialize_ttl_recalculate_only = 1,
         non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.memory_chunk_ivf
(
    `org`             LowCardinality(String),
    `namespace`       LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `set_id`          UInt64 DEFAULT 0,
    `cid`             UInt32 DEFAULT 0,
    `band`            UInt32 DEFAULT 0,
    `part_key`        UInt32 DEFAULT if(band = 0, cityHash64(org, namespace) % 64, band + cid % 8),
    `agent`           LowCardinality(String),
    `user_id`         String DEFAULT '-',
    `session_id`      String,
    `chunk_index`     UInt32,
    `content_sha256`  FixedString(64),
    `embedding`       Array(BFloat16),
    `created_at`      DateTime,
    INDEX user_bloom user_id TYPE bloom_filter GRANULARITY 1
)
ENGINE = MergeTree
PARTITION BY part_key
ORDER BY (org, namespace, embedding_model, set_id, cid, agent, user_id, session_id, chunk_index, content_sha256)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
