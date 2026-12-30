-- Each content batch log row names its org (docs/architecture/cells.md#content-shards): a
-- move of an org between cells finds an org's rows by `org`, copies them with the org's
-- other rows, fences their inserts and removes them from the old cell, so a restore on the
-- new cell replays the org's batches from before the move. A row written before this file
-- names none; no org's rows were written then. A name, no memory or document content.
ALTER TABLE loom.content_batch_logs
    ADD COLUMN IF NOT EXISTS `org` LowCardinality(String) DEFAULT '' AFTER `ns_id`;
