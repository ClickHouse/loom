-- The decisions a speaker erasure's `speaker` wait records, which its release purges before
-- it changes the document (docs/architecture/content-shards.md#erasure): carried from
-- `loom.erasure_hold_waits`, whose `decision_keys` the cell's release reads, and named
-- again before a purge deletes their heads. Each is a decision's key, as the cell's row
-- holds it.
ALTER TABLE hold_waits ADD COLUMN IF NOT EXISTS `decision_keys` Array(String) DEFAULT [];
