-- Repository id stamped on each conversation turn's embedding row so `conversation.search`
-- with `repo` runs its vector leg instead of falling back to words alone. '' on rows without
-- a `repo` metadata stamp and on rows written by a build without this column; a
-- repo-filtered search never matches ''.
ALTER TABLE loom.conversation_embeddings
    ADD COLUMN IF NOT EXISTS repo String DEFAULT '';

-- Backfill `repo` on existing live embedding rows from each turn's latest stored metadata.
-- Matches `label_set_id` so derived-shadow copies for different readers never cross-copy
-- `repo`. Bounded threads and execution time keep memory modest; re-running skips rows
-- already stamped. When no live turn carries `metadata.repo`, the guard skips the scan.
INSERT INTO loom.conversation_embeddings
SELECT e.* REPLACE (c.repo AS repo)
FROM loom.conversation_embeddings AS e FINAL
INNER JOIN (
    SELECT org, namespace, agent, thread_id, msg_id, label_set_id,
           argMax(JSONExtractString(metadata, 'repo'), ts) AS repo
    FROM loom.conversations
    GROUP BY org, namespace, agent, thread_id, msg_id, label_set_id
    HAVING argMax(tombstoned_at, ts) IS NULL AND repo != ''
) AS c
    ON e.org = c.org
   AND e.namespace = c.namespace
   AND e.agent = c.agent
   AND e.thread_id = c.thread_id
   AND e.msg_id = c.msg_id
   AND e.label_set_id = c.label_set_id
WHERE e.repo = ''
  AND e.tombstoned_at IS NULL
  AND (SELECT count() FROM (
      SELECT 1 FROM loom.conversations
      WHERE tombstoned_at IS NULL AND JSONExtractString(metadata, 'repo') != ''
      LIMIT 1
  )) > 0
SETTINGS max_execution_time = 240, max_threads = 4,
         max_bytes_before_external_group_by = 268435456, max_block_size = 8192,
         min_insert_block_size_rows = 8192, min_insert_block_size_bytes = 0;
