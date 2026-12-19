-- The shard group of a registry entry (schemas/migrations/290_code_repo_shard_group.sql):
-- which group of workers pods runs it; '' is the default group. The column is the
-- ClickHouse table's, under the same name and default, and the last of its order
-- (tests/unit/test_pg_code_repos.py keeps the two alike).
ALTER TABLE loom.code_repos ADD COLUMN IF NOT EXISTS shard_group text NOT NULL DEFAULT '';
