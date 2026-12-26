-- The stem a loom.code_repos row's namespace was named with at `code.repo.add`: `code-<stem>` for
-- the repository's main line and `code-<stem>-<branch>` for each branch added to it later.
-- '' for an operator entry's access row, every row written before this file and an add
-- that names none; the stem is then the last segment of the repository's path. Additive: a
-- running pod of the previous build reads the table by column name, writes a new row without
-- the column and copies an existing row whole, so it keeps working and keeps a value a newer
-- pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `name_stem` LowCardinality(String) DEFAULT '';
