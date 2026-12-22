-- Labels on rows written from reads of other namespaces (docs/architecture/labels.md).
-- A head row carries the sorted label entries a reader must hold (`input_namespaces`:
-- '<namespace>#<incarnation>' or 'user:<subject>'), their set id (`label_set_id`, 0 for an
-- unlabelled row), the removals it carries (`reach_removed`: '<namespace>#<incarnation>:<rule>')
-- and the run it was derived in. Rows read without their head carry the set id and the
-- removals. No column joins a sort key: a labelled row sits in its target's shadow,
-- `<namespace>~derived`, which sorts apart by its namespace. Every build that runs this
-- migration carries the columns through its rewrites; none writes another value yet.
ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.memory_records
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.conversations
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.session_briefs
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.skills
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.knowledge_reports
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
-- A target with labelled blocks holds one more (org, namespace) partition, its shadow's.
ALTER TABLE loom.working_memory
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';

ALTER TABLE loom.chunks
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.memory_embeddings
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.memory_chunks
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.conversation_embeddings
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];
ALTER TABLE loom.memory_record_fields
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [];

ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
-- Modify the insert trigger in place while adding the label columns to its query.
ALTER TABLE loom.memory_versions_mv MODIFY QUERY
SELECT
    org, namespace, agent, user_id, session_id, memory_key, memory_type, value,
    value_json, confidence, source_trace, version, tombstoned_at, created_at,
    expires_at, pinned, run_id, entities, memory_id, redacted_at, redaction_reason,
    status, requires_review, conflict_with, duplicate_of, evidence_count, recall_count, last_recalled_at,
    cross_promoted_from_memory_id, cross_promoted_from_namespace, tags, files, concepts,
    superseded_by, rejection_reason, temporal_anchor, temporal_confidence, updated_at,
    valid_at, valid_to, invalid_at, char_limit, reinforcement_count, last_reinforced_at,
    mentioned_at, source_resource_id, content_sha256, verified_by, verified_at,
    verified_sha256, grounding, evidence, sensitivity, actor, source_class, lock_mode,
    lock_reason, lock_until, locked_by, locked_at, on_expire, expire_reason,
    retention_days, org_retention_days, warm_days, capture_origin, capture_sha256,
    client_op_id, evidence_class, input_namespaces, label_set_id, reach_removed,
    derived_from_run
FROM loom.memory;

ALTER TABLE loom.memory_record_versions
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.memory_record_versions_mv MODIFY QUERY
SELECT
    record_id, org, namespace, schema_id, schema_name, memory_key, memory_id,
    identity_agent, user_id, session_id, record_json, status, valid_at, valid_to, version,
    created_at, updated_at, tombstoned_at, input_namespaces, label_set_id, reach_removed,
    derived_from_run
FROM loom.memory_records;

ALTER TABLE loom.session_brief_revisions
    ADD COLUMN IF NOT EXISTS `input_namespaces` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `label_set_id` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `reach_removed` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `derived_from_run` String DEFAULT '';
ALTER TABLE loom.session_brief_revisions_mv MODIFY QUERY
SELECT
    org, namespace, brief_key, revision, agent, user_id, session_id, head_sha, trigger,
    author, sections, rendered, events_total, source_chars, brief_chars, actor, updated_at,
    tombstoned_at, version, repo, branch, input_namespaces, label_set_id, reach_removed,
    derived_from_run
FROM loom.session_briefs;

-- A shadow's label sets: which label entries each set id stands for. One read per shadow
-- answers which sets a request may read.
CREATE TABLE IF NOT EXISTS loom.label_sets
(
    `org` LowCardinality(String),
    `namespace` String,
    `label_set_id` UInt64,
    `input_namespaces` Array(String),
    `first_at` DateTime64(3) DEFAULT now64(3),
    `actor` String DEFAULT '',
    -- set by the verified clear once no row carries the set
    `removed` UInt8 DEFAULT 0,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, label_set_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- The removals a target's rows carry, one row each: a read loads a target's entries in one
-- key range. `est_rows` is a planning estimate; `cleared` is set only once a verifying count
-- found no row carrying the entry.
CREATE TABLE IF NOT EXISTS loom.label_removals
(
    `org` LowCardinality(String),
    `namespace` String,
    `removed_namespace` String,
    `incarnation` UInt64,
    `rule` LowCardinality(String),
    `est_rows` UInt64 DEFAULT 0,
    `counted_at` DateTime64(3) DEFAULT now64(3),
    `cleared` UInt8 DEFAULT 0,
    `actor` String DEFAULT '',
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, removed_namespace, incarnation, rule)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- Each erased namespace's incarnation: the second its erasure was recorded times 10^9, 0
-- for a namespace never erased. A label entry names the incarnation it was written under, so an
-- entry of an earlier one is held by no reader.
CREATE TABLE IF NOT EXISTS loom.namespace_incarnations
(
    `org` LowCardinality(String),
    `namespace` String,
    `incarnation` UInt64,
    `erased_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- A namespace's label options: the namespaces every row of it is labelled with
-- (`default_label`), the bots a working namespace works for, who may declassify, and the
-- two switches.
CREATE TABLE IF NOT EXISTS loom.namespace_label_settings
(
    `org` LowCardinality(String),
    `namespace` String,
    `default_label` Array(String) DEFAULT [],
    `working_for` Array(String) DEFAULT [],
    -- 'admin' or 'group:<id>' (collections only)
    `declassify_role` String DEFAULT 'admin',
    `label_person_writes` UInt8 DEFAULT 0,
    `declassify_review` UInt8 DEFAULT 0,
    `set_by` String DEFAULT '',
    `set_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
