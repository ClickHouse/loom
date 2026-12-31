-- Each document's newest row of loom.documents, its key, version, revision, deletion,
-- ingestion time, label columns and writer alone, one row a document
-- (docs/architecture/labels.md, "Reading labelled rows"). The label term of a held list's
-- page and of held_now (`held_items.listed`, `held_items.held_counts`) judges each held
-- row by its document's newest row here. loom.documents is partitioned by month, so a read
-- of its rows at a set of addresses costs a granule of every partition for each address;
-- this table holds no partition key, so the same read costs the granules of those
-- addresses alone. A row here holds no content, so a granule holds 256 rows: at 64, the
-- size of loom.documents' granules, a sparse hold reads a quarter of the rows but spends
-- more on the index analysis of four times the marks than it saves, and a compressed
-- block spans several granules either way.
--
-- The view writes a row inside every insert into loom.documents, a build's that predates
-- the table too, and FINAL keeps the newest version. A delete of loom.documents rows
-- reaches no view: a statement that deletes a document's newest rows at known addresses
-- is followed by a write of those addresses' rows here again from what loom.documents
-- still holds (server/knowledge/store/document_label_heads.py), and an erasure deletes the
-- rows of its scope in a step after the documents'. An address with no row here keeps
-- none of its held rows. No projection: an erasure deletes rows with a lightweight delete.
-- No TTL here: the retention reconcile gives the table the documents' TTL on the copied
-- ingested_at (server/storage/retention_overrides.py), as it gives loom.documents theirs.
--
-- The view is created before the copy of the stored rows: a row inserted between them is
-- written by both, at one version, which a merge makes one. The copy reads every row of
-- loom.documents, its small columns alone, without FINAL: the table's merges keep each
-- document's newest version, where a read with FINAL holds a merge stream for every part
-- of a month. It can run again: it writes the same versions, and a version the view wrote
-- since stays the newest.
--  * Each insert thread holds a block of up to min_insert_block_size_bytes to sort and
--    write: one insert thread, 64 MiB blocks and two read threads kept the copy at 0.5 GB.
--    At 14 million documents (19.6 million rows in 651 unmerged parts, 18 a month) it took
--    39 s on clickhouse-local, against 1.9 GB with FINAL and 5.0 GB in 6 s with the
--    defaults.
--  * No max_execution_time: a copy that outlasts the runner's read timeout finishes on
--    the server, and the file's rerun copies the same versions again.
CREATE TABLE IF NOT EXISTS loom.document_label_heads
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `version` UInt64,
    `revision` UInt64 DEFAULT 0,
    `superseded_at` Nullable(DateTime),
    `ingested_at` DateTime DEFAULT now(),
    `input_namespaces` Array(String) DEFAULT [],
    `label_set_id` UInt64 DEFAULT 0,
    `reach_removed` Array(String) DEFAULT [],
    `derived_from_run` String DEFAULT '',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT ''
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.document_label_heads_mv TO loom.document_label_heads
AS SELECT org, namespace, source_uri, version, revision, superseded_at, ingested_at,
          input_namespaces, label_set_id, reach_removed, derived_from_run, agent, user_id,
          session_id, actor, source_class
FROM loom.documents;

INSERT INTO loom.document_label_heads
    (org, namespace, source_uri, version, revision, superseded_at, ingested_at,
     input_namespaces, label_set_id, reach_removed, derived_from_run, agent, user_id,
     session_id, actor, source_class)
SELECT org, namespace, source_uri, version, revision, superseded_at, ingested_at,
       input_namespaces, label_set_id, reach_removed, derived_from_run, agent, user_id,
       session_id, actor, source_class
FROM loom.documents
SETTINGS max_threads = 2, max_insert_threads = 1, min_insert_block_size_bytes = 67108864;
