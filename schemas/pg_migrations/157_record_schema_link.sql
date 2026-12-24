-- The Postgres half of schemas/migrations/388_memory_schema_link.sql under the Postgres memory
-- authority: a record schema's declared link, the same JSON text, '' for none
-- (server/memory/store/pg_record_schemas.py).
ALTER TABLE loom.record_schemas ADD COLUMN IF NOT EXISTS link_json text NOT NULL DEFAULT '';
