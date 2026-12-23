-- What agents ask a person to change on a pinned or protected memory
-- (`memory.suggest_change`), held apart from the memory until the person decides it. One
-- row per memory, asked change and asking session (`requester`), and one decision row a
-- change (`requester` = ''). Counts are row counts, so two agents that ask at once lose
-- nothing, and a session that asks again replaces its own row.
-- It holds memory text: erased with the namespace, the memory's user or the asker's, and
-- either session, and deleted when the memory is redacted or hard-deleted. No TTL: a
-- change a person rejected stays rejected. ClickHouse under both memory authorities.
-- Nothing writes a row until every live replica runs this migration
-- (`CHANGE_REQUESTS_MIGRATION` in server/memory/domain/change_requests.py): an older
-- replica's erasure has no step for the table.
CREATE TABLE IF NOT EXISTS loom.memory_change_requests
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `memory_id` UUID,
    -- sha256 hex of the action and the normalized suggested text
    `fingerprint` FixedString(64),
    -- '' is the decision row, else a hash of who asked and in which session or run
    `requester` String,
    `memory_key` String,
    -- the memory's own identity
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- text, delete, retire, move, unpin, unverify, lower, reject or expire
    `action` LowCardinality(String),
    -- JSON text, '' for any action but `text`
    `suggested_value` String DEFAULT '' CODEC(ZSTD(3)),
    `reason` String DEFAULT '' CODEC(ZSTD(3)),
    -- the version the asker read, and the hash of its text
    `base_version` UInt64 DEFAULT 0,
    `base_sha256` String DEFAULT '',
    `asked_by` String DEFAULT '',
    `asked_agent` LowCardinality(String) DEFAULT '',
    `asked_session` String DEFAULT '',
    `asked_at` DateTime64(3),
    -- open, accepted, rejected, or closed: settled by the memory's own state
    `state` LowCardinality(String) DEFAULT 'open',
    `decided_by` String DEFAULT '',
    `decided_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, memory_id, fingerprint, requester)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
