-- The native backups `loom backup run` takes (server/cli/backup.py), one row per attempt
-- state: a backup of a table group (governance, memory or content; server/core/backup_groups.py)
-- writes a `running` row at its point, then one `completed` or `failed` row with the same
-- (table_group, point); a read takes argMax(status, finished_at) on that pair. The retention
-- restamp pauses while a recent `running` row stands. `base_point` is the epoch for a full
-- backup and the base's point for an incremental one; `destination_digest` hashes the
-- destination name and path, never the location; `detail` is JSON (path, tables, bytes,
-- loom_version, schema_head, retaken, error, mutations_in_flight, in_flight_since).
-- Deployment-wide, no tenant data. No TTL: the journal's key retirement reads every
-- completed point younger than governance_journal_object_lock_days, about a hundred rows a
-- day.
CREATE TABLE IF NOT EXISTS loom.backup_points
(
    `table_group` LowCardinality(String),
    `point` DateTime64(3),
    `started_at` DateTime64(3),
    `finished_at` DateTime64(3),
    `status` Enum8('completed' = 1, 'failed' = 2, 'running' = 3),
    `base_point` DateTime64(3) DEFAULT toDateTime64(0, 3),
    `destination_digest` String DEFAULT '',
    `probe_differing` UInt64 DEFAULT 0,
    `actor` String DEFAULT '',
    `detail` String DEFAULT '' CODEC(ZSTD(3))
)
ENGINE = MergeTree
ORDER BY (table_group, point)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
