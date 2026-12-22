-- Who builds the index of a loom.code_repos entry, as the `indexer` key of an operator
-- entry says it: `local` (this deployment's workers clone and index it) or `external`
-- (another Loom instance ships its index, and this deployment starts no git for it).
-- `code.repo.add` writes it; no op changes it. Every row written before this file, and
-- every add that names none, reads `local`, which is what each of them is. A row of any
-- other value is left out of the registry snapshot.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `indexer` LowCardinality(String) DEFAULT 'local';
