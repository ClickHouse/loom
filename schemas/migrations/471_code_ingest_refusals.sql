-- The files a reconciliation's backfill read at the head and ingest refused (a binary, a
-- file of no language), one row a path naming the blob it refused. The next measure of
-- missing paths leaves a path out while the head holds it at that blob, and retires the row
-- once the head no longer holds the path, the path has a file row or the scope excludes it.
-- Paths and blob ids; no memory content. Older builds keep a capped map in the reconcile
-- state and never read it.
CREATE TABLE IF NOT EXISTS loom.code_ingest_refusals
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `path` String,
    `blob_sha` FixedString(40),
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, path)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
