-- The label sets whose items left Loom (docs/architecture/labels.md, "When items leave"): one
-- row per label set of a derived shadow that carries an item no list can admit any more,
-- because its document was deleted, its source or mirror removed, or the set lost an item
-- to an erasure. The label item upkeep writes a row when it finds such a set and the same
-- row again with `removed` 1 once every item has a list again; the worklist lists the rows
-- that carry a live set to the people who may delete them. Ids only: no content, no item and
-- no person.
CREATE TABLE IF NOT EXISTS loom.label_items_gone
(
    `org` LowCardinality(String),
    `namespace` String,
    `label_set_id` UInt64,
    `found_at` DateTime64(3) DEFAULT now64(3),
    `removed` UInt8 DEFAULT 0,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, label_set_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
