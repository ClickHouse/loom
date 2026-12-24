-- Composite reads (docs/features/knowledge.md#composite-reads): one row per declared version
-- of a named composite read of a namespace, keyed by the digest of its description and
-- declaration. `declaration` holds the canonical JSON of its parameters and parts; `state`
-- is pending, approved, superseded or removed, and a change of state writes the next
-- version of the same key; reads take FINAL. At most one digest of a name is approved,
-- the one that serves. The row names no person: the audit row of each op says who set,
-- approved or removed a digest. Census: admin-authored declarations, no memory content.
-- Written only once every replica runs this file
-- (`server.knowledge.app.composites.COMPOSITES_MIGRATION`).
CREATE TABLE IF NOT EXISTS loom.knowledge_composites
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `name` String,
    `digest` String,
    `description` String,
    `declaration` String,
    `state` LowCardinality(String),
    `set_at` DateTime64(3),
    `approved_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, name, digest)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
