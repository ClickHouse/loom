-- The Postgres head's columns for `loom.code_repos.org_readable`, `git_dir`,
-- `scip_checkout_dir`, `git_extra_branches`, `git_fetch_pr_heads` and `trunk` (ClickHouse
-- migration 450_code_repo_entry_settings.sql), with the same defaults. Last in the table, as
-- the ClickHouse columns are.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS org_readable smallint NOT NULL DEFAULT 0
        CHECK (org_readable BETWEEN 0 AND 255),
    ADD COLUMN IF NOT EXISTS git_dir text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS scip_checkout_dir text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS git_extra_branches text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS git_fetch_pr_heads smallint NOT NULL DEFAULT 1
        CHECK (git_fetch_pr_heads BETWEEN 0 AND 255),
    ADD COLUMN IF NOT EXISTS trunk smallint NOT NULL DEFAULT 0
        CHECK (trunk BETWEEN 0 AND 255);
