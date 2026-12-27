-- An agent's mentor read under a label scope that is not plain, computed once for every
-- process whose reader has that scope (server/memory/app/stored_advice.py); a read under a
-- plain scope is in loom.stored_advice. `scope` is the digest of the scope's `cache_key`
-- (`LabelScope.digest`), so a reader is served only a read counted under its own scope.
-- `body` is the answer as JSON: counts, shares, flags and the server's own codes and texts,
-- no key, value, user or sample. The newest `computed_at` of a key is its row. An old
-- build's mentor never reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.scoped_advice
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `kind` LowCardinality(String),
    `agent` String,
    `window_seconds` UInt32,
    `scope` String,
    `computed_at` DateTime64(3),
    `body` String
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (org, namespace, kind, agent, window_seconds, scope)
TTL toDateTime(computed_at) + toIntervalDay(7)
SETTINGS non_replicated_deduplication_window = 1000, index_granularity = 1024;
