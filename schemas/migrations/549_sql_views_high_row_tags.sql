-- sql_v1_memories and sql_v1_memory_history serve a `high` row, whose value they
-- withhold, without its people tags (`decision:owner:<key>`, `decision:maker:<key>`), as
-- every read that serves a `high` decision without its value does
-- (`decision_schema.TAGS_WITHOUT_VALUE_SQL`). The memories view tests the row's own
-- sensitivity. The history view tests `ever_high`, by which it withholds the value of
-- every version of a key that is `high` in any version. The row's other tags are served
-- as stored, as are all the tags of a row the view's test does not hold for. Each view is
-- replaced with the same columns, sources, scope and filters: the memories view is
-- migration 474's and the history view migration 486's, but for `tags`.

CREATE OR REPLACE VIEW loom.sql_v1_memories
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
    if(redacted_at IS NULL AND sensitivity != 'high',
       if(length(toString(value_json)) > 2, toString(value_json), value),
       NULL) AS value,
    multiIf(redacted_at IS NOT NULL, 'redacted', sensitivity = 'high', 'sensitive', '')
        AS value_withheld,
    version, status, confidence, pinned,
    if(sensitivity = 'high', arrayFilter(t -> NOT (startsWith(lowerUTF8(t), 'decision:owner:')
        OR startsWith(lowerUTF8(t), 'decision:maker:')), tags), tags) AS tags,
    sensitivity, source_class, actor,
    if(redacted_at IS NULL AND sensitivity != 'high', content_sha256, NULL) AS content_sha256,
    created_at, updated_at, expires_at, valid_at, invalid_at
FROM loom.memory FINAL
WHERE tombstoned_at IS NULL
  AND status NOT IN ('rejected', 'tombstoned')
  AND ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$');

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
    version, status, confidence, pinned,
    if(ever_high, arrayFilter(t -> NOT (startsWith(lowerUTF8(t), 'decision:owner:')
        OR startsWith(lowerUTF8(t), 'decision:maker:')), tags), tags) AS tags,
    sensitivity, source_class, actor,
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
