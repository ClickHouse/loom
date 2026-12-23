-- The centroids an `ivf` read routes a query by (docs/architecture/clickhouse.md).
--
-- loom.vector_centroids holds each generation of a scope's cluster centres: one row per
-- cluster id, the unit mean of the vectors trained into it, and the rows assigned to it
-- when the generation was written. A generation is written whole by the `ivf` build
-- (server/knowledge/app/vector_ivf_build.py) and never changed: reads move to it through
-- the scope's `generation` state row, and the generations below it are deleted once no
-- read can still route by them. A namespace erasure deletes every row of the namespace,
-- and a user erasure every document generation of each namespace it touched.
--
-- The rows carry no identity column, but a centroid can equal one chunk's vector: a
-- training seed, or the mean of a cluster of one row. The sort key makes one scope's
-- generation one key range, which a reader loads at once.
CREATE TABLE IF NOT EXISTS loom.vector_centroids
(
    `org`              LowCardinality(String),
    `namespace`        LowCardinality(String),
    `vector_class`     LowCardinality(String),
    `scope`            String DEFAULT '',
    `embedding_model`  LowCardinality(String),
    `generation`       UInt32,
    `cid`              UInt32,
    `centroid`         Array(Float32) CODEC(NONE),
    `rows`             UInt64,
    `sample_seed`      UInt64 DEFAULT 0,
    `trained_at`       DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
ORDER BY (org, namespace, vector_class, scope, embedding_model, generation, cid)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
