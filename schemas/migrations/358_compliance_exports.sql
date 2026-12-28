-- One row per evidence pack export (`compliance.export`, POST /v1/compliance/pack), and a
-- new version of it as the export runs, ends or fails. A row holds ids, the window, the
-- sections, sizes and the manifest's digest, never pack content: a pack is streamed to its
-- caller and not stored. `actor` is the exporting principal, blanked by a user erasure.
CREATE TABLE IF NOT EXISTS loom.compliance_exports
(
    `org` LowCardinality(String),
    `export_id` String,
    `actor` String,
    `window_start` DateTime,
    `window_end` DateTime,
    `sections` Array(LowCardinality(String)),
    `state` LowCardinality(String),       -- running | done | failed
    `bytes` UInt64 DEFAULT 0,
    `manifest_sha256` String DEFAULT '',
    `key_id` String DEFAULT '',
    `error` LowCardinality(String) DEFAULT '',
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, export_id)
SETTINGS non_replicated_deduplication_window = 1000, index_granularity = 256;
