-- The authoritative versions carry the restore's opaque mutation identity.
ALTER TABLE loom.memory ADD COLUMN IF NOT EXISTS restore_mutation_id String DEFAULT '';
ALTER TABLE loom.memory_versions ADD COLUMN IF NOT EXISTS restore_mutation_id String DEFAULT '';
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS restore_setup_id String DEFAULT '';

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
    retention_days, org_retention_days, warm_days, capture_origin, restore_mutation_id
FROM loom.memory;

-- Keep operation-level receipts after version retention or erasure removes the evidence.
-- The journal holds no memory IDs, subjects, values, or per-memory digests.
CREATE TABLE IF NOT EXISTS loom.namespace_restore_progress
(
    org LowCardinality(String),
    namespace LowCardinality(String),
    snapshot_id UUID,
    event LowCardinality(String),
    batch UInt32,
    details String
)
ENGINE = MergeTree
ORDER BY (org, namespace, snapshot_id, batch, event)
SETTINGS non_replicated_deduplication_window = 1000;
