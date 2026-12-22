-- Who builds the index of a repository entry under the Postgres authority, as
-- schemas/migrations/332_code_repo_indexer.sql adds it in ClickHouse: `local` or
-- `external` (another Loom instance ships its index). Every row before this file reads
-- `local`, which is what each of them is.
ALTER TABLE loom.code_repos ADD COLUMN IF NOT EXISTS indexer text NOT NULL DEFAULT 'local';
