-- The record time of a read that carried a time field, and a lookup by request id
-- (docs/architecture/read-receipts.md).
--
-- `as_of_ns`: the record time, in epoch nanoseconds, of the read that served the item
-- when the read carried a time field; 0 for a read of today's state. A row stored
-- without the column reads as 0, so a receipt an older build wrote is a read of
-- today's state.
ALTER TABLE loom.read_receipts ADD COLUMN IF NOT EXISTS `as_of_ns` UInt64 DEFAULT 0;

-- The index serves "what did this request serve". It is not materialized: parts
-- written from here on carry it, and a lookup of an older request reads the older parts
-- under the caller-shaped limits.
ALTER TABLE loom.read_receipts ADD INDEX IF NOT EXISTS request_id_bloom_idx request_id TYPE bloom_filter(0.01) GRANULARITY 1;
