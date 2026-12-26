-- Who wrote a passage and how its writer knows it (docs/features/provenance.md).
-- `author_kind` is '' (unknown), person, bot or agent: per chunk, since one chat document
-- holds passages by people and by bots, and per document for its one author or the kind
-- every passage shares. `evidence_class` is '' (unknown), firsthand, reported or inferred,
-- as the writer declared it. Both are written only once every live process runs this
-- migration (server/core/ifc.PROVENANCE_MIGRATION): an older build's rewrite of
-- a Postgres head would drop them.
ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS `author_kind` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `evidence_class` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.chunks
    ADD COLUMN IF NOT EXISTS `author_kind` LowCardinality(String) DEFAULT '';
-- An ingestion's author kind is decided when the job is queued, and a draft's when it is
-- written, where the writer's token is read: the worker that publishes the job holds no
-- request, and the person who publishes a draft did not write it.
ALTER TABLE loom.knowledge_ingestions
    ADD COLUMN IF NOT EXISTS `author_kind` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.document_drafts
    ADD COLUMN IF NOT EXISTS `author_kind` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `evidence_class` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS `evidence_class` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS `evidence_class` LowCardinality(String) DEFAULT '';
-- Modify the insert trigger in place while adding the class to its query.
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
    client_op_id, evidence_class
FROM loom.memory;
-- The authors a chat source leaves out of the copies it writes: member and bot ids, and
-- `answer_app` for the posts whose message metadata event type is `loom_answer`, which
-- every source leaves out unless an admin clears the list.
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `exclude_authors` Array(String) DEFAULT ['answer_app'];
