-- loom.code_store_term_df: a multi-branch repository's lexical statistics, recomputed
-- from the store's live rows by the store sweep (docs/architecture/code-index-architecture.md,
-- "Multi-branch repositories"). The columns of loom.code_term_df under the store's
-- namespace, plus the generation that wrote them: `term = ''` holds N (in `df`) and avgdl.
-- A recompute writes every term of a new generation, then its `''` row, then deletes the
-- older generations, so a reader that takes the newest generation with a `''` row reads
-- one whole recompute. Not a refreshable view's target (that table's DELETE never ends),
-- and not fed by insert: the views over loom.code_chunks never subtract, so a released
-- member's terms would stay counted.
CREATE TABLE IF NOT EXISTS loom.code_store_term_df
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `term` String,
    `df` UInt32,
    `avgdl` Float32 DEFAULT 0,
    `refreshed_at` DateTime DEFAULT now(),
    `generation` UInt64
)
ENGINE = MergeTree
ORDER BY (org, namespace, term, generation)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
