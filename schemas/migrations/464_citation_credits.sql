-- Citation credits (docs/architecture/read-receipts.md, "Citation credits").
--
-- loom.citation_credits: one row per item a citing call cited and checked, against the
-- citing run: a quote an assistant answer carried that its reads verified, a `found`
-- answer of knowledge.citations.check, or a person's `correct` or `partly_correct` label
-- on an answer. Identifiers and versions only: no content, no quote and no query text.
-- Sorted as loom.read_receipts is, so the credits of an item are one primary-key range,
-- and the bloom index serves "what did this run credit". No schema TTL: the retention
-- pass keeps the table for `retention_read_receipts_days`, as it keeps the receipts the
-- credits are read against (server/storage/retention_overrides.py). Erased per namespace
-- and per user (user_id or actor).
--
-- This file's number is also the write gate (citation credits store MIGRATION): nothing
-- writes the table until every live process runs it, since an older process's erasure
-- has no step for it.
CREATE TABLE IF NOT EXISTS loom.citation_credits
(
    `ts` DateTime DEFAULT now(),
    `org` LowCardinality(String),
    -- The namespace that holds the item.
    `namespace` LowCardinality(String),
    -- 'document' or 'memory'.
    `kind` LowCardinality(String),
    -- The document's source URI, or the memory key.
    `item_key` String,
    -- The cited revision of a document, or the cited version of a memory.
    `version` UInt64 DEFAULT 0,
    -- Document: the stored version of the row a citation check compared. 0: none compared.
    `doc_version` UInt64 DEFAULT 0,
    -- Document: the chunk cited. -1: the whole item.
    `chunk_idx` Int32 DEFAULT -1,
    -- The citing run; 'req:' + the request id for a call that declared none.
    `run_id` String,
    -- 'quote_verified', 'citation_check' or 'person_label'.
    `basis` LowCardinality(String),
    -- The op that wrote the credit.
    `operation` LowCardinality(String),
    `request_id` String DEFAULT '',
    -- The citing principal, kind:subject from the token.
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'observed',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    -- 1 when the credential vouches for user_id: the user the token is pinned to, an
    -- answer's asker or a label's labeler. A user the request only names is 0.
    `user_bound` UInt8 DEFAULT 0,
    `session_id` String DEFAULT '-',
    INDEX run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX ts_minmax_idx ts TYPE minmax GRANULARITY 1,
    -- A private mirror's items take no credit, and no citation names a code store.
    CONSTRAINT ordinary_namespaces_only CHECK NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (org, namespace, kind, item_key, ts)
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1, index_granularity = 8192;
