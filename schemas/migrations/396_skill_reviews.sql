-- One person's approval of one draft. Only a separate publish changes what
-- sessions read. Builds that predate reviews continue folding the skill's acts.
CREATE TABLE IF NOT EXISTS loom.skill_reviews
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `name` String,
    `revision` UInt32,
    `content_sha256` String,
    `actor` String,
    `admin` UInt8,
    `at` DateTime64(3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `source_class` LowCardinality(String) DEFAULT 'asserted'
)
ENGINE = MergeTree
ORDER BY (org, namespace, name, revision, content_sha256, actor)
SETTINGS non_replicated_deduplication_window = 1000;
