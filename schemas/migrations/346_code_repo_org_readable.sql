-- A column of a loom.code_repos row that only the operator's configuration set until now:
-- whether every member of the org reads the index (`org_readable`, 1 yes). A row written
-- before this file, and an add that names none, reads 0, not org-readable, as a row always
-- has. Additive: a running pod of the previous build reads the table by column name, writes
-- a new row without the column and copies an existing row whole, so it keeps working and
-- keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `org_readable` UInt8 DEFAULT 0;
