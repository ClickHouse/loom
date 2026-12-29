-- A read finds a document version retired by a row of loom.chunk_supersessions under the
-- model label of the chunk rows it reads. An embedding rebuild publishes the chunk rows
-- of every label under its target's label, and carries each retirement to that label
-- before it publishes. This writes each retired version whose row is under a label no
-- chunk row holds, once under every label the chunk rows hold, at the earliest time such
-- a row retired it.
--
-- It writes nothing where the chunk rows hold every retirement's label, or where the
-- chunk table is empty. A label that a chunk row of any org holds is left out whole: a
-- retirement under it is written under no other label. The table replaces on (org,
-- namespace, embedding_model, source_uri, doc_version), so a second run leaves one row a
-- version and label, and the statement may be run again by hand. It writes only from
-- rows the table still holds: a retirement whose row the retired-version purge deleted
-- is not written again. It reads the retirement table and the labels of loom.chunks, and
-- names no org: a rebuild publishes every org's rows. The columns, the sort key and the
-- engine are unchanged.
INSERT INTO loom.chunk_supersessions
    (org, namespace, embedding_model, source_uri, doc_version, superseded_at)
SELECT s.org, s.namespace, l.embedding_model, s.source_uri, s.doc_version,
       min(s.superseded_at)
FROM loom.chunk_supersessions AS s
CROSS JOIN (SELECT DISTINCT embedding_model FROM loom.chunks) AS l
WHERE s.embedding_model NOT IN (SELECT DISTINCT embedding_model FROM loom.chunks)
GROUP BY s.org, s.namespace, l.embedding_model, s.source_uri, s.doc_version;
