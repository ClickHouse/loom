-- Entity pairs: the suggestions the entity suggestion pass writes between entity addresses,
-- and the decisions namespace admins make on them
-- (docs/architecture/entity-identity.md#the-suggestion-pass). Ends are canonical addresses,
-- the lesser on the left, so a pair has one key whichever end it was found from. A
-- suggestion row has `decision_id` ''. A version is nanoseconds; reads take FINAL. A
-- namespace erasure deletes the namespace's rows; a user erasure rewrites the user out of
-- the rows they wrote or revoked. Nothing is written until every live replica runs this file
-- (`entity_kinds.ENTITY_PAIRS_MIGRATION`).
CREATE TABLE IF NOT EXISTS loom.entity_pairs
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` LowCardinality(String) DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `kind` LowCardinality(String),
    `left_address` String,
    `right_address` String,
    `decision_id` String DEFAULT '',
    `pair_kind` Enum8('mention_record' = 1, 'record_record' = 2),
    `state` Enum8('open' = 1, 'decided' = 2, 'dropped' = 3, 'same' = 4, 'different' = 5),
    `name_score` Float32 DEFAULT 0,
    `shared_keys` Array(LowCardinality(String)) DEFAULT [],
    `co_mentions` UInt32 DEFAULT 0,
    -- person keys of the records the pair names, for a person's erasure
    `person_keys` Array(String) DEFAULT [],
    `keep` String DEFAULT '',
    `reason` String DEFAULT '',
    `opened_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `decided_at` Nullable(DateTime64(3, 'UTC')) DEFAULT NULL,
    `revoked_at` Nullable(DateTime64(3, 'UTC')) DEFAULT NULL,
    `revoked_by` String DEFAULT '',
    `revoke_reason` String DEFAULT '',
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX idx_right right_address TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_decision decision_id TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_person_keys person_keys TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_actor actor TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, kind, left_address, right_address, decision_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

-- The suggestion pass reads the mention links written after its watermark. Parts written
-- before this file are read whole until they merge: no index is materialized here.
ALTER TABLE loom.item_links ADD INDEX IF NOT EXISTS idx_version version TYPE minmax GRANULARITY 1;
