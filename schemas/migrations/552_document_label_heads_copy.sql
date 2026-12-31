-- Every row loom.documents holds, copied into loom.document_label_heads, whose view, created
-- by the file before this one, writes the rows inserted since; the table's merges keep each
-- document's newest version (docs/architecture/labels.md, "Reading labelled rows").
--  * Without FINAL: a read with FINAL holds a merge stream for every part of a month.
--  * A rerun (the runner re-runs every statement of a file that did not finish) copies
--    nothing the table already holds: a row is left out where the table holds its address
--    at its version or a later one, whose head it cannot be, by the address's 64-bit hash.
--    A collision leaves a document uncopied, at a negligible rate, and its held values
--    left out until its next write, which fails closed.
--  * max_execution_time stays under the runner's shortest read timeout (300 s), so
--    ClickHouse cancels a statement the runner gave up on instead of leaving it running
--    under the next attempt; the blocks it wrote stay, and the rerun leaves them out.
--  * Each insert thread holds a block of up to min_insert_block_size_bytes to sort and
--    write: one insert thread, 64 MiB blocks and two read threads keep the copy small. On
--    clickhouse-local held to two CPUs, 19.6 million rows in 591 unmerged parts took 24 s
--    and 480 MB; a rerun after half of them were copied took 19 s and 885 MB (the newest
--    version of each address held), and one after all of them 12 s, copying none.
--  * A deployment too large to copy inside that bound is refused before this file by the
--    document_label_heads_copy precheck (server/core/schema/prechecks.py), which names
--    `loom document-label-heads-fill`. That command ends by writing the marker row read
--    below; the statement then reads nothing and the file is recorded.
INSERT INTO loom.document_label_heads
    (org, namespace, source_uri, version, revision, superseded_at, ingested_at,
     input_namespaces, label_set_id, reach_removed, derived_from_run, agent, user_id,
     session_id, actor, source_class)
SELECT d.org, d.namespace, d.source_uri, d.version, d.revision, d.superseded_at,
       d.ingested_at, d.input_namespaces, d.label_set_id, d.reach_removed,
       d.derived_from_run, d.agent, d.user_id, d.session_id, d.actor, d.source_class
FROM loom.documents AS d
LEFT ANY JOIN
(
    SELECT cityHash64(org, namespace, source_uri) AS address, max(version) AS newest
    FROM loom.document_label_heads
    GROUP BY address
) AS h ON cityHash64(d.org, d.namespace, d.source_uri) = h.address
WHERE (SELECT count() FROM loom.document_label_heads
       WHERE org = '' AND namespace = '' AND source_uri = 'copied') = 0
  AND (h.newest IS NULL OR d.version > h.newest)
SETTINGS max_execution_time = 240, max_threads = 2, max_insert_threads = 1,
         min_insert_block_size_bytes = 67108864, join_use_nulls = 1;
