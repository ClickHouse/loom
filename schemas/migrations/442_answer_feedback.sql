-- Answer feedback (docs/architecture/assistant.md, "Answer feedback").
--
-- loom.answer_feedback: one 'answer' row per finished assistant answer (its text's
-- SHA-256, the namespaces it read, its resolved citations, its audience and its asker),
-- one 'label' row per labeler of the run, and one 'judge' row per online-judge
-- fingerprint. No question or answer text is stored. A label's note is the labeler's
-- own words. Every row of a run shares `answered_at`, so the run replaces and expires
-- within one monthly part. Each row carries the retention it was written under.
-- Erased per namespace (the home namespace, or any namespace the answer read) and per
-- user (labeler, user_id, actor, or a user audience).
--
-- This file's number is also the write gate (feedback store ANSWER_FEEDBACK_MIGRATION):
-- nothing writes the table until every live process runs it, since an older process's
-- erasure has no step for it.
CREATE TABLE IF NOT EXISTS loom.answer_feedback
(
    -- When the answer finished; copied onto every label of the run.
    `answered_at` DateTime64(3),
    -- When this version was inserted; a close keeps the label's.
    `ts` DateTime64(3) DEFAULT now64(3),
    `org` LowCardinality(String),
    -- The answer's home namespace.
    `namespace` LowCardinality(String),
    `run_id` String,
    -- 'answer', 'label' or 'judge'.
    `kind` LowCardinality(String),
    -- '' on the answer row; the labeler's key on a label; 'judge:' + fingerprint.
    `labeler` String DEFAULT '',
    -- 'person' or 'automation' on a label, 'judge' on a judge row, '' on the answer row.
    `labeler_kind` LowCardinality(String) DEFAULT '',
    `label` LowCardinality(String) DEFAULT '',
    `criteria` Map(LowCardinality(String), LowCardinality(String)) DEFAULT map(),
    `note` String DEFAULT '',
    `answer_sha256` String DEFAULT '',
    -- The online judge's fingerprint in force when the row was written; '' for none.
    `fingerprint` String DEFAULT '',
    `namespaces_read` Array(String) DEFAULT [],
    `citations` Array(Tuple(
        kind LowCardinality(String),
        namespace String,
        item_key String,
        version UInt64,
        chunk_idx Int32,
        verified UInt8,
        doc_id String)) DEFAULT [],
    -- The answer's audience principal (answer row only); '' when it read as the asker.
    `audience` String DEFAULT '',
    -- 0: open. Set when an admin closes a label.
    `closed_at` DateTime64(3) DEFAULT toDateTime64(0, 3),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `retention_days` UInt16 DEFAULT 365,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    -- The run's lookup by id alone, which the sort key cannot serve without a namespace.
    -- No index serves an erasure's predicates, which compare derived values: the saga,
    -- off the request path, reads the org's rows of the table.
    INDEX run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1,
    -- Every reserved name is refused (`naming.RESERVED_NAME_PATTERN`): a private mirror's
    -- answers are never recorded, and neither a code store nor a derived shadow
    -- (`<namespace>~derived`) is an answer's home.
    CONSTRAINT ordinary_namespaces_only
        CHECK NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived)$')
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(answered_at)
ORDER BY (org, namespace, run_id, kind, labeler)
TTL toDateTime(answered_at) + toIntervalDay(retention_days)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
