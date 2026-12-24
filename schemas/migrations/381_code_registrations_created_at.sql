-- loom.code_registrations stamps each row with the time it was written, as every other
-- loom.code_* table does: the row builder (server/code/store/index/rows.py) fills
-- `created_at`. Metadata only: no part is rewritten. A build without the column reads and
-- writes the table by its own column list, so its rows take the default.
ALTER TABLE loom.code_registrations
    ADD COLUMN IF NOT EXISTS `created_at` DateTime DEFAULT now() AFTER `tombstoned_at`;
