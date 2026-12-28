-- The mining state of each document a mining source stores (docs/features/knowledge.md).
--
-- loom.decision_mining: one row per document of a source that mines decisions, written by
-- the decision_mining worker. A row names the document by address and the revision to
-- mine, and holds no text: `said_at` orders the choice newest first, `ripe_at` is when
-- the document may be mined (a thread waits the quiet period after its last message),
-- `state` is where its mining stands. No TTL: a TTL delete on a ReplacingMergeTree can
-- drop a key's newest ('mined') row and leave an older 'pending' one, which would mine
-- the document again. A row leaves with its document: the worker deletes the row of a
-- document it reads as removed, and the namespace erasure deletes the rows of the
-- namespace (`namespace` or `doc_namespace`).
--
-- knowledge_source_controls.mining_json: a source's mining options as JSON, '' when none
-- is set. A worker-assigned source keeps its `mine_decisions` switch here, since every
-- assignment rewrites its registration row's options.
--
-- This file's number is also the gate (DECISION_MINING_MIGRATION in
-- server/knowledge/domain/mining.py): the worker mines, and knowledge.source.update writes
-- `mining_json`, only once every live process runs it, since an older process still mines
-- in its sync pass and its erasure has no step for the table.
CREATE TABLE IF NOT EXISTS loom.decision_mining
(
    `org` LowCardinality(String),
    -- The source's namespace, where its decisions are written.
    `namespace` LowCardinality(String),
    `source_id` UUID,
    -- Where the document is stored.
    `doc_namespace` String,
    `source_uri` String,
    -- The revision to mine: the source revision, with the text hash where one is kept.
    `revision` String,
    -- 'meeting', 'chat', 'email', 'issue' or 'document'.
    `origin` LowCardinality(String),
    -- The document's last message time, else its item time: the newest-first order.
    `said_at` DateTime64(3, 'UTC'),
    `ripe_at` DateTime64(3, 'UTC'),
    -- 'pending', 'queued', 'waiting', 'mined', 'skipped' or 'failed'.
    `state` LowCardinality(String),
    -- Why a row waits, was skipped or failed: a code, never a text.
    `reason` LowCardinality(String) DEFAULT '',
    -- Failed tries at `revision`.
    `tries` UInt8 DEFAULT 0,
    -- Waits at `revision` with no try counted: chunks not searchable yet, a channel's
    -- notice, or a label that cannot be stored or read yet.
    `waits` UInt16 DEFAULT 0,
    `mined_revision` String DEFAULT '',
    `mined_at` Nullable(DateTime64(3, 'UTC')) DEFAULT NULL,
    -- The last try's model spend.
    `spent_usd` Float64 DEFAULT 0,
    `version` UInt64,
    INDEX source_uri_bloom_idx source_uri TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, source_id, doc_namespace, source_uri)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;

ALTER TABLE loom.knowledge_source_controls ADD COLUMN IF NOT EXISTS `mining_json` String DEFAULT '';
