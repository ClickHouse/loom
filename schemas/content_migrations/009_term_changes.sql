-- The terms each `term_df` insert changes, by the hour it landed in
-- (docs/architecture/content-shards.md#term-statistics): the term statistics refresh
-- reads an hour once it has settled, copies those terms' counts to the cell's
-- `loom.content_term_stats`, then drops the hour's partition. Every writer of `term_df`
-- feeds it through the view, the recount and a move's rebuild too.
CREATE TABLE IF NOT EXISTS term_changes
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `term` UInt64,
    `hour` DateTime
)
ENGINE = ReplacingMergeTree
PARTITION BY hour
ORDER BY (org_id, ns_id, term)
SETTINGS non_replicated_deduplication_window = 1000, primary_key_lazy_load = 0, max_bytes_to_merge_at_max_space_in_pool = 4294967296, number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free_entries_to_lower_merges};

CREATE MATERIALIZED VIEW IF NOT EXISTS term_changes_mv TO term_changes
AS SELECT org_id, ns_id, term, toStartOfHour(now()) AS hour FROM term_df;
