-- The Postgres head's column for `loom.code_repos.name_stem` (ClickHouse migration
-- 333_code_repo_name_stem.sql): the stem the row's namespace was named with at `code.repo.add`,
-- '' for none. Last in the table, as the ClickHouse column is.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS name_stem text NOT NULL DEFAULT '';
