-- What decision mining spends per source and day (docs/features/knowledge.md).
--
-- loom.decision_mining_spend: one summed row per (source, UTC day, kind), written by the
-- decision_mining worker after each document it mines: `mining` for the extraction's
-- model calls, `lineage` for the calls that place a mined decision among the stored ones.
-- A source's daily mining budget counts both. It holds sums only: no address, text or
-- person. Kept 400 days.
--
-- This file's number is also the gate (MINING_SPEND_MIGRATION in
-- server/knowledge/domain/mining.py): knowledge.source.add and update write a source's
-- mining options only once every live process runs it, since an older process mines with
-- no budget or selection.
CREATE TABLE IF NOT EXISTS loom.decision_mining_spend
(
    `org` LowCardinality(String),
    -- The source's namespace.
    `namespace` LowCardinality(String),
    `source_id` UUID,
    `day` Date,
    -- 'mining' or 'lineage'.
    `kind` LowCardinality(String),
    -- The removal a row's spend answers, so such spend sums apart from the rest without a
    -- new sort key; '' for mining and lineage, which answer none.
    `removal_id` String DEFAULT '',
    `spent_usd` Float64,
    `calls` UInt32
)
ENGINE = SummingMergeTree((spent_usd, calls))
ORDER BY (org, namespace, source_id, day, kind, removal_id)
TTL day + INTERVAL 400 DAY
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
