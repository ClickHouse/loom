-- Write telemetry (server/observability/write_trace.py): where a write's time goes.
-- A request row (`step` '') is one request whose durable write of a memory or its shared
-- copy, a record, a working memory entry or a conversation message returned: its wall
-- (`latency_ms`), the time from its start to that return (`accepted_ms`), the wall of each
-- traced span it ran, summed per name (`span_ms`; spans nest, so walls overlap), its
-- ClickHouse statements, its wait on model providers and whether it failed. A step row is
-- one step such a request left to run after its answer (`step` names it): `latency_ms` is
-- the step's own run, `lag_ms` the time from its queueing to its end, with its own spans
-- and statements and whether it raised. Rows hold the org, the namespace, the operation,
-- the request id and numbers: no content, key, agent or user. The request id joins
-- loom.agent_events. Old builds never read or write the table.
CREATE TABLE IF NOT EXISTS loom.write_trace
(
    `ts` DateTime64(3) DEFAULT now64(3),
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `operation` LowCardinality(String),
    `request_id` String,
    `step` LowCardinality(String) DEFAULT '',
    `latency_ms` UInt32 DEFAULT 0,
    `accepted_ms` UInt32 DEFAULT 0,
    `lag_ms` UInt32 DEFAULT 0,
    `span_ms` Map(String, UInt32) DEFAULT map(),
    `ch_statements` UInt32 DEFAULT 0,
    `provider_ms` UInt32 DEFAULT 0,
    `failed` Bool DEFAULT false
)
ENGINE = MergeTree
PARTITION BY toDate(ts)
ORDER BY (org, namespace, operation, ts)
TTL toDateTime(ts) + toIntervalDay(30)
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1, index_granularity = 8192;
