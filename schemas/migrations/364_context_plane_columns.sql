-- Columns of memories, their code links, turns and namespaces, and an index that finds a
-- session's ledger rows and receipts. Metadata only: no part is rewritten.

-- Who pinned and who verified a memory, and when somebody last said it is still true.
--  * `pinned_by` and `verified_via`: '' (a person, or not recorded) or `agent`. A reader
--    takes '' for a person's, so a row of an older build reads as one. `agent` is written
--    only once every live process runs this migration
--    (server/core/ifc.HOLD_COLUMNS_MIGRATION): an older build carries the columns in
--    ClickHouse, so its pin over an agent's would keep `agent`.
--  * `confirmed_at`: the last verification of the text the row holds, NULL when nobody
--    verified it.
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS `pinned_by` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `verified_via` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `confirmed_at` Nullable(DateTime) DEFAULT NULL;
ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS `pinned_by` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `verified_via` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `confirmed_at` Nullable(DateTime) DEFAULT NULL;
-- Modify the insert trigger in place while adding the columns to its query.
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
    derived_from_run, pinned_by, verified_via, confirmed_at
FROM loom.memory;

-- When Loom marked a link's code as changed or gone, and which functions its code calls
-- changed since the memory was written.
--  * `changed_at`: when the link took the stale state it carries; 1970 on a link that is
--    not stale, and on a stale one of an older build, which reads as `checked_at`.
--  * `deps_changed`: the newest changed functions, each with the commit that changed it and
--    when Loom recorded it; `deps_more` counts the ones left out.
--  * `deps_checked_commit`: the commit the two were computed at; '' is not computed. An
--    older build's rewrite of a link resets all four, so its reader computes them again.
ALTER TABLE loom.memory_code_links
    ADD COLUMN IF NOT EXISTS `changed_at` DateTime DEFAULT toDateTime(0),
    ADD COLUMN IF NOT EXISTS `deps_changed` Array(Tuple(
        path String,
        name String,
        commit String,
        at DateTime)) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `deps_more` UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `deps_checked_commit` String DEFAULT '';

-- A session's rows inside an org's window, as run_id_bloom_idx finds a run's. Not
-- materialized, since that would be a mutation over every part: the parts written before
-- it are read in full.
ALTER TABLE loom.agent_events
    ADD INDEX IF NOT EXISTS session_id_bloom_idx session_id TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE loom.agent_events_private
    ADD INDEX IF NOT EXISTS session_id_bloom_idx session_id TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE loom.read_receipts
    ADD INDEX IF NOT EXISTS session_id_bloom_idx session_id TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE loom.read_receipts_private
    ADD INDEX IF NOT EXISTS session_id_bloom_idx session_id TYPE bloom_filter(0.01) GRANULARITY 1;

-- What the client of a turn ran under: its plugin's version, when it recalled
-- (`first`, `topic`, `on` or `off`) and the arm of its recall holdout (`on` or
-- `holdout`). '' when the client did not say.
ALTER TABLE loom.agent_turn_usage
    ADD COLUMN IF NOT EXISTS `plugin_version` LowCardinality(String) DEFAULT '' AFTER `reasoning_tokens`,
    ADD COLUMN IF NOT EXISTS `recall_mode` LowCardinality(String) DEFAULT '' AFTER `plugin_version`,
    ADD COLUMN IF NOT EXISTS `recall_arm` LowCardinality(String) DEFAULT '' AFTER `recall_mode`;

-- Two rules of a namespace, each '' when off.
--  * `memory_protection`: `people` keeps an agent from changing a memory a person pinned
--    or verified.
--  * `clean_up_auto`: `misleading` or `misleading_and_unused`, the memories a daily pass
--    expires.
-- An older build's namespace.register writes the row without them, which turns both off.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `memory_protection` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `clean_up_auto` LowCardinality(String) DEFAULT '';
