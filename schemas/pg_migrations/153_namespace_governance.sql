-- A namespace's memory protection and automatic clean-up, on the registry's head as on its
-- ClickHouse mirror (schemas/migrations/364_context_plane_columns.sql): '' is off. A build
-- without the columns leaves them as stored.
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS memory_protection text NOT NULL DEFAULT '';
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS clean_up_auto text NOT NULL DEFAULT '';
