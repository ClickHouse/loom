-- loom.code_registrations gains `created_at`, which the row builder
-- (server/code/store/index/rows.py) fills on each row it writes, as for every other table
-- in its registry but the two computed ones, code_symbol_stats and code_unit_risk, which
-- take `computed_at`. Metadata only: no part is rewritten, and a row stored before this
-- migration reads the time of the read until a merge stores a value. A build without the
-- column reads and writes the table by its own column list, so its rows take the default.
ALTER TABLE loom.code_registrations
    ADD COLUMN IF NOT EXISTS `created_at` DateTime DEFAULT now() AFTER `tombstoned_at`;
