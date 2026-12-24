-- A recheck time flags a fact instead of expiring it. `recheck_at` is when the row is due
-- for a fresh look (NULL = never), `recheck_after_seconds` the cadence a confirmation
-- moves it forward by (0 = none). A read derives `recheck_due` as `recheck_at <= now()`:
-- nothing sweeps or rewrites a row when the time passes, and a due row is still served.
-- An older build's version carries both columns forward (`rmt_carry`).
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS recheck_at Nullable(DateTime) DEFAULT NULL;
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS recheck_after_seconds UInt32 DEFAULT 0;
ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS recheck_at Nullable(DateTime) DEFAULT NULL;
ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS recheck_after_seconds UInt32 DEFAULT 0;
-- Modify the insert trigger in place while adding the recheck columns to its query.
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
    derived_from_run, pinned_by, verified_via, confirmed_at, recheck_at, recheck_after_seconds
FROM loom.memory;
