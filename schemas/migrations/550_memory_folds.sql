-- loom.memory_folds: the usage fold's score of each memory, one row per memory
-- (docs/architecture/clickhouse.md, "Usage counters"). loom.memory_reinforcement keeps one
-- row per (namespace, agent, user_id, memory_key), the values of whichever memory of the
-- key the fold wrote last: two sessions' copies of a key, or two copies under different
-- labels in a derived shadow, share it, so a copy a reader is not served can replace or
-- take away the score of the copy it is. Here the sort key ends with memory_id, so each
-- memory keeps its own row and a reader takes the row of the memory it reads, under the
-- name that row is stored in.
--
-- A sort key is CREATE-only, so this is a table of its own beside the old one, which the
-- build before this one still reads and writes during a rollout (rolling upgrades, the
-- rule on this file). This file's number is the fold's gate (`usage_score.FOLD_MIGRATION`):
-- once every live process runs it, the fold folds every memory's totals again into this
-- table, which then holds what no older build folds any more.
CREATE TABLE IF NOT EXISTS loom.memory_folds
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `memory_key` String,
    `memory_id` UUID,
    `reinforcement_count` UInt32 DEFAULT 1,
    `last_reinforced_at` DateTime DEFAULT now(),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, agent, user_id, memory_key, memory_id)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;

-- The rows the new build reads from its first boot: each identity's newest folded row,
-- which names the one memory the readers of the old table give its score, at its own
-- version, so a fold this build writes later replaces it. An older row of the identity
-- can hold a score its memory has since lost, and a row of the zero id names no memory:
-- neither is copied, and the fold's pass over every memory's totals writes those memories
-- again. A rerun copies the same rows at the same versions, which the table merges.
INSERT INTO loom.memory_folds
    (org, namespace, agent, user_id, memory_key, memory_id, reinforcement_count,
     last_reinforced_at, version)
SELECT org, namespace, agent, user_id, memory_key, newest.1, newest.2, newest.3, newest.4
FROM (
    SELECT org, namespace, agent, user_id, memory_key,
           argMax((memory_id, reinforcement_count, last_reinforced_at, version), version)
               AS newest
    FROM loom.memory_reinforcement
    GROUP BY org, namespace, agent, user_id, memory_key
)
WHERE newest.1 != toUUID('00000000-0000-0000-0000-000000000000')
SETTINGS optimize_aggregation_in_order = 1, max_execution_time = 240;
