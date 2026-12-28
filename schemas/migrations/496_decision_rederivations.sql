-- The decision versions a privacy removal stripped while another source still supports them
-- (docs/architecture/decision-lineage.md, "Re-derivation").
--
-- loom.decision_rederivations: one row per decision version whose author's document a
-- privacy removal took. The removal's pass empties the version's words and queues it here
-- (`pending`); the decision_rederive worker states it again from the remaining sources' own
-- words (`done`), or purges it once `due_at` passes (`purged`). A row holds references only:
-- the decision's key and record id, the removal's id, the remaining sources' addresses,
-- memory version numbers, a state, a reason and a spend, never a word of any source.
--
-- This file's number is also the gate (DECISION_REDERIVE_MIGRATION in
-- server/memory/domain/decision_rederive.py): the cascade queues a version and the worker
-- runs only once every live process runs it; before then such a version is purged.
CREATE TABLE IF NOT EXISTS loom.decision_rederivations
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `memory_key` String,
    -- The record version re-derived.
    `record_id` String,
    -- The removal that stripped it, and its cause.
    `removal_id` String,
    `cause` LowCardinality(String),
    -- The latest the version may wait: the removal's time plus a privacy removal's bound.
    `due_at` DateTime64(3, 'UTC'),
    -- The remaining sources' addresses, `<doc namespace>/<address>`.
    `sources` Array(String),
    -- The decision's memory versions the removal's purge redacts, as read before the
    -- strip: the strip changes the version's statement, so a later read no longer maps
    -- these memory versions to it.
    `scrub` Array(UInt64),
    -- 'pending', 'done' or 'purged'.
    `state` LowCardinality(String),
    -- What a version not re-derived by `due_at` becomes: 'purge'.
    `on_fail` LowCardinality(String) DEFAULT 'purge',
    -- Why the last try failed or waited, or why the version was purged.
    `reason` LowCardinality(String) DEFAULT '',
    `spent_usd` Float64 DEFAULT 0,
    -- Failed tries; a wait for the cap or a hold counts none.
    `tries` UInt16 DEFAULT 0,
    -- Whether the worker may try the version: false until the removal's pass purged the
    -- memory versions that held the removed words.
    `released` Bool DEFAULT false,
    -- The earliest next try once released.
    `next_at` DateTime64(3, 'UTC'),
    `version` UInt64,
    INDEX removal_idx removal_id TYPE bloom_filter GRANULARITY 1,
    -- The worker's scans of every org's pending rows skip the granules of rows that ended.
    INDEX state_set state TYPE set(8) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, agent, user_id, session_id, memory_key, record_id)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
