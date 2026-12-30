-- The store a branch reads its chunk content from (see the ClickHouse table
-- loom.code_chunk_members); '' for a branch with rows of its own. `pinned`: rows of its own by
-- choice, so the repository does not hold the branch in the store.
ALTER TABLE loom.code_repos ADD COLUMN IF NOT EXISTS content_store text NOT NULL DEFAULT '';
ALTER TABLE loom.code_repos ADD COLUMN IF NOT EXISTS pinned smallint NOT NULL DEFAULT 0;
