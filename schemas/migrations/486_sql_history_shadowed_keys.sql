-- sql_v1_memory_history leaves out every version of a key whose newest version in its
-- namespace is a deletion while the namespace's derived shadow holds a live head of the
-- key: a keyed write stored in the shadow (a revision drawn from reads the namespace's
-- readers may not share, such as a labelled one) tombstones the namespace's head, and the
-- versions before it would read as the key's history to a user no view lets read its
-- current version. A key whose namespace head stays live (a row kept for one person beside
-- the shared one) reads as before. The rule decides by where the heads are, never by a
-- label, so it reads no label set. The namespace's side comes from the versions the view
-- reads already. The shadow's side reads the heads of the granted namespaces' shadows by
-- the primary key; a shadow is a name suffix, which the key cannot narrow, so under a `*`
-- grant it reads the namespace of every head of the granted orgs, and under a global grant
-- of every head, and the rest of the heads in a shadow alone. The columns, the scope and
-- the reserved-name filter are migration 474's.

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
    if(redacted_at IS NULL AND NOT ever_high,
       if(length(toString(value_json)) > 2, toString(value_json), value),
       NULL) AS value,
    multiIf(redacted_at IS NOT NULL, 'redacted', ever_high, 'sensitive', '') AS value_withheld,
    version, status, confidence, pinned, tags, sensitivity, source_class, actor,
    if(redacted_at IS NULL AND NOT ever_high, content_sha256, NULL) AS content_sha256,
    created_at, updated_at, tombstoned_at
FROM
(
    SELECT *,
        max(sensitivity = 'high') OVER (
            PARTITION BY org, namespace, agent, user_id, session_id, memory_key) AS ever_high,
        argMax(tombstoned_at IS NOT NULL, version) OVER (
            PARTITION BY org, namespace, agent, user_id, session_id, memory_key) AS head_deleted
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
