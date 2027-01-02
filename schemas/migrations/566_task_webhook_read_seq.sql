-- How far the webhook worker has read an inbox's events. `last_seq` stays the position a
-- receiver was told of (the next notice's `since_seq`); the worker reads on from the
-- greater of the two, past events no notice carries. 0 on every row an older build
-- writes, which reads on from `last_seq` and passes those events again.
ALTER TABLE loom.task_webhook_cursor
    ADD COLUMN IF NOT EXISTS `read_seq` UInt64 DEFAULT 0 AFTER `last_seq`;
