-- Keep the answer and its display excerpt verbatim. Only the search indexes
-- and the content vector include the situations in which this answer applies.
ALTER TABLE loom.memory ADD COLUMN IF NOT EXISTS applies_when Array(String) DEFAULT [];
ALTER TABLE loom.memory_versions ADD COLUMN IF NOT EXISTS applies_when Array(String) DEFAULT [];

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
    derived_from_run, pinned_by, verified_via, confirmed_at, capture_demote_days, applies_when
FROM loom.memory;

ALTER TABLE loom.memory_embeddings ADD COLUMN IF NOT EXISTS applies_when Array(String) DEFAULT [];
ALTER TABLE loom.memory_embeddings
    MODIFY COLUMN content_excerpt_lc String MATERIALIZED lower(arrayStringConcat(arrayPushBack(applies_when, content_excerpt), ' ')) CODEC(ZSTD(3)),
    MODIFY COLUMN content_excerpt_stem String MATERIALIZED arrayStringConcat(arrayMap(t -> stem(t, 'en'), splitByNonAlpha(content_excerpt_lc)), ' ') CODEC(ZSTD(3));
