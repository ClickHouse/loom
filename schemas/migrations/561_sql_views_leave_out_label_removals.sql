-- No sql_v1 view lists a row that carries a label removal (`reach_removed`). A write whose
-- label is empty is stored in its target namespace with the removals its label dropped,
-- and once the rule behind a removal no longer holds, a Loom read hides the row from a
-- reader who does not hold the removed namespace (`label_scope.namespaces_sql`). A SQL
-- user carries no label scope and a view cannot tell whether a removal lapsed, so the
-- views leave out every such row, as a count kept for every reader counts only rows with
-- `empty(reach_removed)`:
--   * sql_v1_memories leaves out a head that carries a removal.
--   * sql_v1_memory_history leaves out a version that carries one, and every version of a
--     key whose newest version carries one. It reads that as `head_removed`, a fourth
--     aggregate over the window its other three read, so the four are computed in one
--     pass over the table's sort order. Both tests sit in the outer query: a version they
--     leave out still counts for `ever_high` and `anonymized_through`.
--   * sql_v1_conversations leaves out a turn row that carries one, as a thread's reads
--     take the label condition on each row. Under the Postgres authority the runner then
--     puts the view's variant in place (server/core/schema/mode_views.py), which tests
--     the same term.
-- The two memory views serve a version whose value they withhold without the tags that
-- are about its text: its set-aside note, a `set-aside-note:` tag
-- (`record_kinds.SET_ASIDE_NOTE`), the words a person gave when setting the row aside,
-- which a redaction drops with the value it scrubs (`redaction._NOTE_DROPPED`); and the
-- two labels a write sets from the text, the `sensitivity:` and `attribute:` tags
-- (`sensitivity.SENSITIVITY_TAG_PREFIX`, `sensitivity.ATTRIBUTE_TAG_PREFIX`). Each view
-- tests them by the condition it serves `value` and `content_sha256` by, and serves the
-- version's other tags as it did. Each view is otherwise the one its last migration left,
-- with the same columns, sources and scope: the memories view is migration 549's, the
-- history view migration 560's and the conversations view migration 474's.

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
    if(redacted_at IS NULL AND sensitivity != 'high', tags,
       arrayFilter(t -> NOT (startsWith(t, 'set-aside-note:')
               OR startsWith(t, 'sensitivity:') OR startsWith(t, 'attribute:')),
           if(sensitivity = 'high',
               arrayFilter(t -> NOT (startsWith(lowerUTF8(t), 'decision:owner:')
                   OR startsWith(lowerUTF8(t), 'decision:maker:')), tags), tags))) AS tags,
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
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND empty(reach_removed);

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
    if(redacted_at IS NULL AND NOT ever_high AND version > anonymized_through, tags,
       arrayFilter(t -> NOT (startsWith(t, 'set-aside-note:')
               OR startsWith(t, 'sensitivity:') OR startsWith(t, 'attribute:')),
           if(ever_high,
               arrayFilter(t -> NOT (startsWith(lowerUTF8(t), 'decision:owner:')
                   OR startsWith(lowerUTF8(t), 'decision:maker:')), tags), tags))) AS tags,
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
            AS anonymized_through,
        argMax(notEmpty(reach_removed), version) OVER (
            PARTITION BY org, namespace, agent, user_id, session_id, memory_key)
            AS head_removed
    FROM loom.memory_versions FINAL
    WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
           OR org IN (SELECT org FROM scope WHERE namespace = '*')
           OR (SELECT count() FROM scope WHERE org = '*') > 0)
      AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
      AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
)
WHERE status != 'rejected'
  AND empty(reach_removed)
  AND NOT head_removed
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

CREATE OR REPLACE VIEW loom.sql_v1_conversations
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    org, namespace, agent, user_id, thread_id, msg_id,
    argMax(role, c.ts) AS role,
    argMax(content, c.ts) AS content,
    max(tokens) AS tokens,
    argMax(run_id, c.ts) AS run_id,
    max(c.ts) AS ts
FROM loom.conversations AS c
WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')
  AND empty(c.reach_removed)
GROUP BY org, namespace, agent, user_id, thread_id, msg_id
HAVING countIf(c.tombstoned_at IS NOT NULL) = 0;
