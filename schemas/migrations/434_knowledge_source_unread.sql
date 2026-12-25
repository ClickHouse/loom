-- loom.knowledge_source_unread: the items a document source's full listing saw and did not
-- read, each with its reason (docs/architecture/document-sources.md, What Loom has not
-- read). At most 500 addresses a listing and part; the exact counts per reason live in the
-- source's sync state. `namespace` is where the item's copies would be: the source's home
-- namespace, or for a source whose every item is private (a mirrored source, one that reads
-- private channels) its mirror, so nothing derived from a private item leaves it.
-- Addresses, reasons and rule ids: no content and no person (a rule id names the rule, an
-- ignored label or the index of the source item that excludes a creator, never a person or
-- the value an exclusion rule matches). A document a person erasure's keep-out entry holds
-- is never written here. Written only once every live replica runs this migration
-- (source_unread.flush), so every build that erases a namespace deletes its rows. Kept 30
-- days.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_unread
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_id` String,
    `home_namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `listing_id` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- excluded | not_member | pending_notice | acl_stale | ignored_label | creator_excluded
    -- | shared_channel | over_cap | too_large | over_budget
    `reason` LowCardinality(String),
    `rule_id` String DEFAULT '',
    `address` String,
    `item_key` String DEFAULT '',
    `item_private` Bool DEFAULT false,
    `seen_at` DateTime64(3, 'UTC'),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_id, listing_id, reason, address)
TTL toDateTime(seen_at) + toIntervalDay(30)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
