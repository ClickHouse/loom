-- Deployment decision strata (docs/features/memory/decision-strata.md).
--
-- loom.decision_strata: a namespace's measurement tasks of mined decisions. Per task one
-- 'task' row (`body`: the stated sampling rule as JSON, no content; `state` open or
-- closed) and one 'item' row per sampled item: a mined decision ('precision': its memory
-- id and key, and the address and revision of the item it was first mined from) or a
-- document ('labelling': its address and the revision pinned at the draw). `namespace` is
-- the task's, never a mirror; `item_namespace` is where the item is stored, its mirror for
-- an item read through its own list (`per_item`). Later rows of the table hold claims,
-- labels (spans and dates, never an item's words), adjudications and the latest report,
-- each copying its item's address. A row that replaces another copies every column of it.
-- Every row of a task carries the task's `expires_at`, so a task replaces and expires
-- within one monthly part. Erased per namespace (`namespace` or `item_namespace`) and per
-- user (`labeller`, `user_id` or `actor`); a privacy removal of an item deletes its rows
-- below the removed revision.
--
-- This file's number is also the write gate (DECISION_STRATA_MIGRATION): nothing writes
-- the table until every live process runs it, since an older process's erasure and
-- privacy purge have no step for it.
CREATE TABLE IF NOT EXISTS loom.decision_strata
(
    `org` LowCardinality(String),
    -- The task's namespace: the collection, never a mirror.
    `namespace` LowCardinality(String),
    `task_id` String,
    -- 'task', 'item', 'claim', 'label', 'adjudication' or 'report'.
    `row_kind` LowCardinality(String),
    -- '' on the task and report rows.
    `item_id` String DEFAULT '',
    -- The folded person of a claim, label or adjudication; '' otherwise.
    `labeller` String DEFAULT '',
    -- 'precision' or 'labelling' on an item's rows.
    `item_kind` LowCardinality(String) DEFAULT '',
    `origin` LowCardinality(String) DEFAULT '',
    -- Where the item is stored: the namespace itself, or its mirror for a per-item item.
    `item_namespace` LowCardinality(String) DEFAULT '',
    `source_uri` String DEFAULT '',
    `revision` UInt64 DEFAULT 0,
    `source_name` LowCardinality(String) DEFAULT '',
    -- The unit a claim takes: a sampled document's item id for it and its linked
    -- documents, else the item's own id.
    `set_id` String DEFAULT '',
    `per_item` UInt8 DEFAULT 0,
    `memory_id` String DEFAULT '',
    `memory_key` String DEFAULT '',
    `body` String DEFAULT '',
    `state` LowCardinality(String) DEFAULT '',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'observed',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `ts` DateTime64(3) DEFAULT now64(3),
    -- The task's draw time plus its lifetime, on every row of the task.
    `expires_at` DateTime,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX source_uri_bloom_idx source_uri TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX labeller_bloom_idx labeller TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX user_id_bloom_idx user_id TYPE bloom_filter(0.01) GRANULARITY 4,
    -- A task belongs to a collection; its per-item items name their mirror apart. Every
    -- reserved name is refused (`naming.RESERVED_NAME_PATTERN`): a mirror, a code store
    -- or a derived shadow (`<namespace>~derived`).
    CONSTRAINT ordinary_namespaces_only
        CHECK NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived)$')
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(expires_at)
ORDER BY (org, namespace, task_id, row_kind, item_id, labeller)
TTL expires_at
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
