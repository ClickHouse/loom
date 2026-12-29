-- The content writers' batch logs are kept 9 days, up from 8
-- (docs/architecture/content-shards.md#backups). A restore from the oldest backup a 7-day
-- window needs replays them from an hour before that backup started, and it started up to
-- the window, a day's backup interval and the look's hour ago: 8 days and 2 hours back. A
-- part written before this file keeps its 8 days, and none is rewritten.
ALTER TABLE loom.content_batch_logs
    MODIFY TTL toDateTime(written_at) + INTERVAL 9 DAY
    SETTINGS materialize_ttl_after_modify = 0;
