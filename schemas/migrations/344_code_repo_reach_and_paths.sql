-- Three columns of a loom.code_repos row that only the operator's configuration set until
-- now: whether every member of the org reads the index (`org_readable`, 1 yes), the
-- directory of the entry's bare mirror (`git_dir`) and the directory of its compiler-tier
-- checkout (`scip_checkout_dir`). A row written before this file, and an add that names
-- none, reads the values a row has always had: not org-readable, and the two directories
-- derived from the org, the repository and the namespace (an empty column). Additive: a
-- running pod of the previous build reads the table by column name, writes a new row
-- without the columns and copies an existing row whole, so it keeps working and keeps a
-- value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `org_readable` UInt8 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `git_dir` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `scip_checkout_dir` String DEFAULT '';
