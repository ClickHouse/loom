-- loom.memory_reinforcement keeps one row for each memory the usage fold folds.
--
-- The sort key gains `memory_id`, a column every build writes from migration 164 on, so a
-- fold of one memory is kept beside the fold of another memory of the same agent, user
-- and key instead of replacing it at merge. A key the writer holds in two sessions is two
-- memories under one such identity, and a reader of one session is not served the other:
-- under the old key the copy folded last replaced the other's row, so a served row's rank
-- moved with a copy its reader cannot read. The columns and the settings are unchanged;
-- the memory id and usage columns and the deduplication window, each added by an ALTER,
-- are restated, since a rebuild carries no ALTER over.
--
-- No later fold replaces a row with the zero id, which builds before migration 164 wrote,
-- or the row of a deleted memory whose key is written again under a new id. No read takes
-- either; each stays until an erasure or a decision purge removes it.
--
-- A sort key is CREATE-only, so the table is rebuilt, not altered. On a database whose
-- memory_reinforcement holds rows, run scripts/ops/table_rebuild.py --table
-- memory_reinforcement with --dry-run, then --yes, then --drop-pre-rebuild --yes, before
-- deploying this file (from 1.4, once migration 164 has applied); the runner then finds
-- the target layout and records the file. On chDB (Loom Lite) the boot copies the rows
-- itself.
--
-- loom: rebuild-if-empty memory_reinforcement

CREATE TABLE loom.memory_reinforcement
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `memory_key` String,
    `reinforcement_count` UInt32 DEFAULT 1,
    `last_reinforced_at` DateTime DEFAULT now(),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    `memory_id` UUID,
    `evidence_total` UInt32 DEFAULT 0,
    `recall_total` UInt32 DEFAULT 0,
    `last_recalled_at` DateTime DEFAULT toDateTime(0)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, agent, user_id, memory_key, memory_id)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;
