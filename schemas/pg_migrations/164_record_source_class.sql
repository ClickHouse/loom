-- The Postgres half of schemas/migrations/412_record_turn_source_class.sql under the
-- Postgres memory authority: the class of a head's record text, as
-- loom.memory_records stores it; '' for a head a build before it wrote, which a read
-- names `imported` (server/memory/store/pg_records.py).
ALTER TABLE loom.records ADD COLUMN IF NOT EXISTS source_class text NOT NULL DEFAULT '';
