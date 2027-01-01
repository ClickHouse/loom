-- Keep the answer and its display excerpt verbatim. Only the search indexes
-- and the content vector include the situations in which this answer applies.
ALTER TABLE loom.memory ADD COLUMN IF NOT EXISTS applies_when Array(String) DEFAULT [];
ALTER TABLE loom.memory_versions ADD COLUMN IF NOT EXISTS applies_when Array(String) DEFAULT [];

ALTER TABLE loom.memory_versions_mv MODIFY QUERY
SELECT
    org, namespace, agent, user_id, session_id, memory_key, memory_type, value,
    value_json, confidence, source_trace, version, tombstoned_at, created_at,
    expires_at, pinned, run_id, entities, memory_id, redacted_at, redaction_reason,
    status, requires_review, conflict_with, duplicate_of, evidence_count, recall_count,
    last_recalled_at, cross_promoted_from_memory_id, cross_promoted_from_namespace, tags,
    files, concepts, superseded_by, rejection_reason, temporal_anchor, temporal_confidence,
    updated_at, valid_at, valid_to, invalid_at, char_limit, reinforcement_count,
    last_reinforced_at, mentioned_at, source_resource_id, content_sha256, verified_by,
    verified_at, verified_sha256, grounding, evidence, sensitivity, actor, source_class,
    lock_mode, lock_reason, lock_until, locked_by, locked_at, on_expire, expire_reason,
    retention_days, org_retention_days, warm_days, capture_origin, capture_sha256,
    client_op_id, evidence_class, input_namespaces, label_set_id, reach_removed,
    derived_from_run, pinned_by, verified_via, confirmed_at, capture_demote_days, seq,
    readers, applies_when
FROM loom.memory;

ALTER TABLE loom.memory_embeddings ADD COLUMN IF NOT EXISTS applies_when Array(String) DEFAULT [];
ALTER TABLE loom.memory_embeddings
    MODIFY COLUMN content_excerpt_lc String MATERIALIZED lower(arrayStringConcat(arrayPushBack(applies_when, content_excerpt), ' ')) CODEC(ZSTD(3)),
    MODIFY COLUMN content_excerpt_stem String MATERIALIZED arrayStringConcat(arrayMap(t -> stem(t, 'en'), splitByNonAlpha(content_excerpt_lc)), ' ') CODEC(ZSTD(3));

-- Count the same words and byte lengths that BM25 scores.
ALTER TABLE loom.memory_doc_stats_refresh MODIFY QUERY
SELECT
    org,
    namespace,
    agent,
    user_id,
    session_id,
    scope,
    embedding_model,
    memory_key,
    toUInt32(length(content_excerpt_lc)) AS excerpt_length,
    version,
    now() AS stats_at,
    version AS ts_hwm
FROM loom.memory_embeddings
WHERE (embedding_dim > 0) AND (tombstoned_at IS NULL) AND (version > (
    SELECT max(ts_hwm)
    FROM loom.memory_doc_stats
    WHERE (org = '') AND (namespace = '')
)) AND (version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10))))
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    '' AS agent,
    '' AS user_id,
    '' AS session_id,
    CAST('private', 'Enum8(\'private\' = 1, \'shared\' = 2)') AS scope,
    '' AS embedding_model,
    '' AS memory_key,
    toUInt32(0) AS excerpt_length,
    max(version) AS sentinel_version,
    now() AS stats_at,
    max(version) AS sentinel_hwm
FROM loom.memory_embeddings
WHERE (version > (
    SELECT max(ts_hwm)
    FROM loom.memory_doc_stats
    WHERE (org = '') AND (namespace = '')
)) AND (version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10))))
HAVING max(version) > 0;

ALTER TABLE loom.memory_term_freq_refresh MODIFY QUERY
SELECT
    org,
    namespace,
    term,
    uniqExactState((toString(agent), user_id, session_id, toString(scope), toString(embedding_model), memory_key)) AS df_state,
    now() AS df_added_at,
    max(version) AS ts_hwm
FROM loom.memory_embeddings
ARRAY JOIN arrayDistinct(arrayFilter(t -> length(t) >= 3, arrayMap(t -> lowerUTF8(t), if(NOT isASCII(content_excerpt_lc) AND match(content_excerpt_lc, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(content_excerpt_lc))), splitByNonAlpha(content_excerpt_lc))))) AS term
WHERE embedding_dim > 0 AND tombstoned_at IS NULL
  AND version > (
      SELECT max(ts_hwm) FROM loom.memory_term_freq
      WHERE org = '' AND namespace = '' AND term = '')
  AND version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10)))
GROUP BY org, namespace, term
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    '' AS term,
    uniqExactStateIf((toString(agent), user_id, session_id, toString(scope), toString(embedding_model), memory_key), 0) AS df_state,
    now() AS df_added_at,
    max(version) AS sentinel_hwm
FROM loom.memory_embeddings
WHERE version > (
      SELECT max(ts_hwm) FROM loom.memory_term_freq
      WHERE org = '' AND namespace = '' AND term = '')
  AND version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10)))
HAVING max(version) > 0;
