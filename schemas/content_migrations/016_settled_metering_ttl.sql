-- The embedding drain meters the queue rows it settles as `embed_queue_settled` by the
-- minute, and a backlog read sums the last hour of them
-- (docs/architecture/content-shards.md#backpressure): such a row leaves a day after its
-- minute, so a namespace the drain works on keeps no more than a day's of them. No shard
-- holds one before this file runs, so no part is rewritten for it.
ALTER TABLE metering MODIFY TTL hour + toIntervalDay(1) DELETE WHERE metric = 'embed_queue_settled'
SETTINGS materialize_ttl_after_modify = 0;
