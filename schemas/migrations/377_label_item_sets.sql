-- A label can carry per-item entries: the items of the mirrored documents its row was
-- derived from (docs/architecture/labels.md, "Per-item entries"). Each distinct item set
-- is stored once, one row per (set, item), under the id of its items; the label set that
-- carries it names it (`item_set_id`) and how many items it holds (`item_count`), so a row's
-- own columns do not change. A set that loads fewer items than `item_count` reads for
-- nobody, and so does one a whole purge of a document retired: it holds a row with an
-- empty mirror and source URI. Every build from this migration on runs each item's check
-- before it serves a row whose label set carries items
-- (`label_scope.PER_ITEM_LABEL_MIGRATION`); no build writes such a row before every live
-- build runs it.
CREATE TABLE IF NOT EXISTS loom.label_item_sets
(
    `org` LowCardinality(String),
    `item_set_id` UInt64,
    -- the access mirror holding the item
    `mirror` String,
    `source_uri` String,
    `first_at` DateTime64(3) DEFAULT now64(3),
    INDEX item_bloom source_uri TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX mirror_bloom mirror TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(first_at)
ORDER BY (org, item_set_id, mirror, source_uri)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

ALTER TABLE loom.label_sets
    -- 0: the set carries no per-item entry
    ADD COLUMN IF NOT EXISTS `item_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `item_count` UInt32 DEFAULT 0;
