-- The narrow coded copy of document vectors (docs/architecture/clickhouse.md).
--
-- loom.chunk_ivf holds one row per version of a chunk that carries a vector: the chunk's
-- key, its identity columns, its label columns, its vector and its retention stamps. A
-- chunk write inserts its copy row first once every live replica runs this migration
-- (server/knowledge/app/chunk_writes.py); no read uses the table yet. Every path that
-- deletes chunk rows deletes their copy rows by key, and the retention module sets the
-- table's TTL as it sets the one of loom.chunks.
--
-- The vector column is declared plain, as on loom.chunks: the runner adds the Quantized
-- codec where the server has it (server/core/schema/vector_codec_ddl.py), so a scan of
-- the codes reads a fraction of the full vectors.
--
-- `cid` and `band` place a row once a namespace's copy is clustered: `cid` 0 is the
-- fresh tier, and a namespace with no band (`band` 0) shares one of 64 partitions with
-- every other such namespace, so the number of tenants adds no partition. A clustered
-- namespace given a band owns the 8 partitions from it. No writer sends `part_key`.
-- `set_id` orders a namespace's rows by the readers they admit; 0 on a plain namespace.
-- `hidden` keeps a hidden chunk out of a scan that leaves hidden chunks out.
--
-- The sort key leads with the tenant prefix every statement carries and keeps versions
-- as rows; index_granularity 256 keeps a keyed read of a candidate short. The bloom
-- indexes serve the keyed erasure deletes, which name a user or an address.
CREATE TABLE IF NOT EXISTS loom.chunk_ivf
(
    `org`                LowCardinality(String),
    `namespace`          LowCardinality(String),
    `embedding_model`    LowCardinality(String),
    `set_id`             UInt64 DEFAULT 0,
    `cid`                UInt32 DEFAULT 0,
    `band`               UInt32 DEFAULT 0,
    `part_key`           UInt32 DEFAULT if(band = 0, cityHash64(org, namespace) % 64, band + cid % 8),
    `source_uri`         String,
    `chunk_idx`          UInt32,
    `doc_version`        UInt64,
    `hidden`             UInt8 DEFAULT 0,
    `agent`              LowCardinality(String) DEFAULT '-',
    `user_id`            String DEFAULT '-',
    `session_id`         String DEFAULT '-',
    `label_set_id`       UInt64 DEFAULT 0,
    `reach_removed`      Array(String) DEFAULT [],
    `embed_input_sha256` String DEFAULT '',
    `embedding`          Array(BFloat16),
    `created_at`         DateTime DEFAULT now(),
    `retention_days`     UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days`          UInt16 DEFAULT 0,
    INDEX user_bloom user_id TYPE bloom_filter GRANULARITY 1,
    INDEX source_bloom source_uri TYPE bloom_filter GRANULARITY 1,
    INDEX embed_input_bloom embed_input_sha256 TYPE bloom_filter GRANULARITY 1
)
ENGINE = MergeTree
PARTITION BY part_key
ORDER BY (org, namespace, embedding_model, set_id, cid, source_uri, chunk_idx, doc_version)
SETTINGS index_granularity = 256, materialize_ttl_recalculate_only = 1,
         non_replicated_deduplication_window = 1000;
