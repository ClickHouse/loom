-- The type an extraction gave an entity in one memory row (`memory_id`, writer `user_id`)
-- holding the value `content_sha256` hashes, one of the namespace's accepted
-- `entity_type` ontology entries at write time. An entity's type is the accepted type
-- with the most distinct rows that hold that value now and may hold graph facts, so a
-- deleted, revised, retired or 'high' row's type stops counting. Reads ask by entity, so
-- the entity leads the sort key. An erasure of a namespace deletes by the key's prefix,
-- one of a writer by `user_id`, and the steps that remove given rows by `memory_id`,
-- through `memory_id_skip`. A replayed insert collapses on the key instead of counting
-- twice.
-- See docs/features/entity-graph.md, "Entity types".
CREATE TABLE IF NOT EXISTS loom.entity_type_rows
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `entity` String,
    `entity_type` LowCardinality(String),
    `memory_id` UUID,
    `user_id` String,
    `content_sha256` FixedString(64),
    INDEX memory_id_skip memory_id TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree
ORDER BY (org, namespace, entity, entity_type, memory_id, user_id, content_sha256)
-- As 032 sets on every MergeTree table: a retried insert keeps its dedup token.
SETTINGS non_replicated_deduplication_window = 1000;
