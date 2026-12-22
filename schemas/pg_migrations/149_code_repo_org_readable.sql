-- The Postgres head's column for `loom.code_repos.org_readable` (ClickHouse migration
-- 344_code_repo_org_readable.sql): whether every member of the org reads the index. Last in
-- the table, as the ClickHouse column is.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS org_readable smallint NOT NULL DEFAULT 0
        CHECK (org_readable BETWEEN 0 AND 255);
