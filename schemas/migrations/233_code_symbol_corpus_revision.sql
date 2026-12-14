-- Symbol publications advance the dependency-repair hint across both tiers.
-- Existing receipts validate the live definitions before adopting this counter.
CREATE TABLE IF NOT EXISTS loom.code_symbol_corpus_revision
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `revision` AggregateFunction(count)
)
ENGINE = AggregatingMergeTree
ORDER BY (org, namespace)
SETTINGS non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.code_symbol_corpus_revision_mv
TO loom.code_symbol_corpus_revision AS
SELECT org, namespace, countState() AS revision
FROM loom.code_symbols
GROUP BY org, namespace;
