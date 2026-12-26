-- The same setting on the registry head as on its ClickHouse mirror.
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS writer_proposals text NOT NULL DEFAULT '';
