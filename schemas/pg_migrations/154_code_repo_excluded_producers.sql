-- The compiler tiers a repository entry never runs, as the ClickHouse column of the same
-- name holds them (migration 368_code_repo_excluded_producers.sql): code.repo.add_branch
-- writes the source entry's list into the branch's row (server/core/pg_code_repos.py), and
-- the registry read takes it back into the entry. '{}' for every row written before this
-- file and for an add that names none. The first boot's copy (head_copied:code_repos)
-- takes each ClickHouse row's list with the row. Tier names, no content. A constant
-- default: no rewrite.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS scip_excluded_producers text[] NOT NULL DEFAULT '{}';
