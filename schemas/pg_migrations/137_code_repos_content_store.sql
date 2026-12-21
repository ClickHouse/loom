-- The store a branch reads its chunk content from (see ClickHouse migration
-- 316_code_chunk_members); '' for a branch with rows of its own.
ALTER TABLE loom.code_repos ADD COLUMN IF NOT EXISTS content_store text NOT NULL DEFAULT '';
