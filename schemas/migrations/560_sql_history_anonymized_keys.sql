-- sql_v1_memory_history withholds `value` and `content_sha256` of every version of a key at
-- or below the newest version an `anonymize` expiry wrote, and answers `value_withheld`
-- `redacted` for each, as `memory.history` lists such a version
-- (`app.past_time.HistoryGuard`). The expiry writes one version, whose `redaction_reason`
-- starts with `expired:anonymize` (`expire_reasons.ANONYMIZED_REASON`), and the key's
-- newest such version decides for every version at or below it; a version written above it
-- is served as any other. The view reads that version as `anonymized_through`, a third
-- aggregate over the window its other two read, a key under one namespace: a filter on one
-- version sees a later expiry, and the three are computed in one pass over the table's sort
-- order. The aggregate is 0 for a key no expiry anonymized, below every version. A derived
-- shadow's rows stay outside the view and the aggregate: `memory.history` counts an expiry
-- stored under the shadow only for a request that may read the shadow's head of the key
-- (`app.past_time.key_wide`), which a label decides and a view cannot check. The view is
-- migration 549's with the same columns, sources, scope and filters, but for the aggregate
-- and the three expressions that read it.

CREATE OR REPLACE VIEW loom.sql_v1_memory_history
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    org, namespace, agent, user_id, session_id, run_id, memory_key, memory_id,
    memory_type,
    if(redacted_at IS NULL AND NOT ever_high AND version > anonymized_through,
       if(length(toString(value_json)) > 2, toString(value_json), value),
       NULL) AS value,
    multiIf(redacted_at IS NOT NULL OR version <= anonymized_through, 'redacted',
        ever_high, 'sensitive', '') AS value_withheld,
    version, status, confidence, pinned,
    if(ever_high, arrayFilter(t -> NOT (startsWith(lowerUTF8(t), 'decision:owner:')
        OR startsWith(lowerUTF8(t), 'decision:maker:')), tags), tags) AS tags,
    sensitivity, source_class, actor,
    if(redacted_at IS NULL AND NOT ever_high AND version > anonymized_through,
       content_sha256, NULL) AS content_sha256,
    created_at, updated_at, tombstoned_at
FROM
(
    SELECT *,
        max(sensitivity = 'high') OVER (
            PARTITION BY org, namespace, agent, user_id, session_id, memory_key) AS ever_high,
        argMax(tombstoned_at IS NOT NULL, version) OVER (
            PARTITION BY org, namespace, agent, user_id, session_id, memory_key) AS head_deleted,
        maxIf(version, startsWith(redaction_reason, 'expired:anonymize')) OVER (
            PARTITION BY org, namespace, agent, user_id, session_id, memory_key)
            AS anonymized_through
    FROM loom.memory_versions FINAL
    WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
           OR org IN (SELECT org FROM scope WHERE namespace = '*')
           OR (SELECT count() FROM scope WHERE org = '*') > 0)
      AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
      AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
)
WHERE status != 'rejected'
  AND NOT (head_deleted
           AND cityHash64(org, namespace, agent, user_id, session_id, memory_key) IN (
               -- The live heads in the shadows in scope, under the name of the
               -- namespace each one shadows, as a hash of the key: 8 bytes a head in
               -- the set. A collision can only hide a deleted key's versions.
               SELECT cityHash64(org, replaceRegexpOne(namespace, '~derived$', ''), agent,
                   user_id, session_id, memory_key)
               FROM loom.memory FINAL
               -- A sort-key column, so the filter may run before the merge: of the
               -- other namespaces' granules it reads the name alone.
               PREWHERE endsWith(namespace, '~derived')
               WHERE ((org, namespace) IN (SELECT org, concat(namespace, '~derived') FROM scope)
                      OR org IN (SELECT org FROM scope WHERE namespace = '*')
                      OR (SELECT count() FROM scope WHERE org = '*') > 0)
                 AND tombstoned_at IS NULL));
