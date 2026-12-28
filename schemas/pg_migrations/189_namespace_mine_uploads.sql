-- Whether the decision mining worker mines a namespace's uploads, on the registry's head as
-- on its ClickHouse mirror (schemas/migrations/491_namespace_mine_uploads.sql). A write sets
-- it only once every live process runs the build that knows it
-- (mining.MINE_UPLOADS_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS mine_uploads boolean NOT NULL DEFAULT false;
