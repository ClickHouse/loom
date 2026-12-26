-- The class of a typed record's text and of a kept turn's, as loom.memory stores a row's
-- (docs/features/provenance.md): a record takes its writer's (a declared downgrade, else
-- `asserted`), and the strictest of its own and the superseded record's when its fold
-- keeps that record's values (copied, then `derived`, then its own); a conflict row the
-- strictest of its two records' classes; a turn the class of the memory.set_from_messages
-- request that sent it. '' is a row a build before this one wrote, which every read names
-- `imported` (`provenance.fenced_class`), so its text is fenced as copied. A class, no
-- content: the erasure steps are unchanged.
ALTER TABLE loom.memory_records
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory_record_versions
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT '';
-- Modify the insert trigger in place while adding the column to its query.
ALTER TABLE loom.memory_record_versions_mv MODIFY QUERY
SELECT
    record_id, org, namespace, schema_id, schema_name, memory_key, memory_id,
    identity_agent, user_id, session_id, record_json, status, valid_at, valid_to, version,
    created_at, updated_at, tombstoned_at, input_namespaces, label_set_id, reach_removed,
    derived_from_run, source_class
FROM loom.memory_records;
ALTER TABLE loom.memory_record_conflicts
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory_evidence
    ADD COLUMN IF NOT EXISTS `source_class` LowCardinality(String) DEFAULT '';
