-- Each blacklist pattern's refusals, by the org and namespace of the refused write
-- (`blacklist_guard.note_hit`): `blacklist.list` serves a pattern's sum and latest over the
-- namespaces its caller reads, so an org or global pattern's figures count no refusal in a
-- namespace or an org the caller cannot read. A process adds its refusals of one key in
-- one row at most once an interval; the merges sum them. Ids and counts, no content: an
-- org's deletion takes its rows.
CREATE TABLE IF NOT EXISTS loom.blacklist_hits
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `pattern_id` UUID,
    `hits` SimpleAggregateFunction(sum, UInt64),
    `last_hit_at` SimpleAggregateFunction(max, DateTime)
)
ENGINE = AggregatingMergeTree
ORDER BY (org, namespace, pattern_id)
SETTINGS non_replicated_deduplication_window = 1000;
