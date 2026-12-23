-- The audiences a repository is served to besides the org-readable code every org audience
-- reads (server/code/app/repo_audience.py): `group:<id>` entries and `public`, set on the
-- trunk, or on a branch that keeps its own readers, by its maintainers (`source` 'op') or by
-- the deployment configuration (`source` 'config', at `config_generation`, with
-- `config_digest` the SHA-256 of the entry's value). One row per repository namespace that
-- ever named an audience; a new value is a new version. Holds no principal id: who changed
-- it is in the audit log and the governance journal. Only this build and later read or
-- write the table, so it needs no fleet gate.
CREATE TABLE IF NOT EXISTS loom.code_repo_audience
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- sorted; 'group:<id>' or 'public'
    `audience_grants` Array(String) DEFAULT [],
    -- 'op' | 'config'
    `source` LowCardinality(String) DEFAULT 'op',
    `config_generation` UInt64 DEFAULT 0,
    `config_digest` String DEFAULT '',
    `set_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
