-- One row per check of each security canary round (server/insights/app/security_canary.py):
-- the check's name, pass, fail or not_run, and a detail of a status code and a refusal code
-- or a word saying why the check did not run. Never a body, a token, a key or a URL. The
-- rows of `security_canary_org` are the deployment's canary evidence, read by Health,
-- `loom doctor --security` and the evidence pack's `canaries` section; TTL keeps 400 days.
CREATE TABLE IF NOT EXISTS loom.security_canaries
(
    `org` LowCardinality(String),
    `round_id` String,
    `check` LowCardinality(String),
    -- pass | fail | not_run
    `result` LowCardinality(String),
    `detail` String DEFAULT '',
    `started_at` DateTime64(3),
    `ended_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(started_at)
ORDER BY (org, started_at, round_id, check)
TTL toDateTime(started_at) + toIntervalDay(400)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
