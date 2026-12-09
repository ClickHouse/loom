-- File publications advance a namespace's dependency-repair change hint.
-- No backfill is needed: a receipt without a revision validates the live corpus.
CREATE TABLE IF NOT EXISTS loom.code_file_corpus_revision
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `revision` AggregateFunction(count)
)
ENGINE = AggregatingMergeTree
ORDER BY (org, namespace)
SETTINGS non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.code_file_corpus_revision_mv
TO loom.code_file_corpus_revision AS
SELECT org, namespace, countState() AS revision
FROM loom.code_files
GROUP BY org, namespace;
