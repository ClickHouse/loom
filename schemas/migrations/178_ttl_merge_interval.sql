-- At most one TTL merge a day per partition on the two event ledgers and the usage
-- ledger, rather than one every 4 hours (the MergeTree default, 14,400 s). Each rewrites
-- the parts it selects of a month's partition, so a month whose rows expire takes about
-- 30 such merges rather than about 180, and an expired row leaves within about a day.
-- Retention bounds what the tables cost; erasure is the deletion guarantee. On a table
-- with no TTL, the default everywhere, these settings change nothing.
ALTER TABLE loom.agent_events MODIFY SETTING merge_with_ttl_timeout = 86400;
ALTER TABLE loom.agent_events_private MODIFY SETTING merge_with_ttl_timeout = 86400;

-- The usage ledger has no TTL yet. Its retention will be one clause for every namespace,
-- keyed on `ts`, the partition key, so an expired part can be dropped whole rather than
-- rewritten, and a MATERIALIZE TTL need only record each part's expiry.
ALTER TABLE loom.memory_usage_events MODIFY SETTING
    merge_with_ttl_timeout = 86400,
    ttl_only_drop_parts = 1,
    materialize_ttl_recalculate_only = 1;
