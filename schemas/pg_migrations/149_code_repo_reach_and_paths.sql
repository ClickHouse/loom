-- The Postgres head's columns for `loom.code_repos.org_readable`, `git_dir` and
-- `scip_checkout_dir` (ClickHouse migration 344_code_repo_reach_and_paths.sql): whether every
-- member of the org reads the index, and the directories of the entry's bare mirror and of
-- its compiler-tier checkout, '' for the derived ones. Last in the table, as the ClickHouse
-- columns are.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS org_readable smallint NOT NULL DEFAULT 0
        CHECK (org_readable BETWEEN 0 AND 255),
    ADD COLUMN IF NOT EXISTS git_dir text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS scip_checkout_dir text NOT NULL DEFAULT '';
