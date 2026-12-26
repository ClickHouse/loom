-- Columns of a loom.code_repos row that only the operator's configuration set until now:
-- whether every member of the org reads the index (`org_readable`, 1 yes), the directories
-- of the entry's bare mirror (`git_dir`) and of its compiler-tier checkout
-- (`scip_checkout_dir`), the globs of the further branches its mirror carries
-- (`git_extra_branches`), whether the mirror carries the open pull requests' heads
-- (`git_fetch_pr_heads`, 1 yes) and whether the entry is its repository's trunk (`trunk`,
-- 1 yes). A row written before this file, and an add that names none, reads what a row has
-- always had: not org-readable, the directories derived from the org, the repository and
-- the namespace (an empty column), no further branch, the PR heads carried, no trunk mark.
-- Additive: a running pod of the previous build reads the table by column name, writes a
-- new row without the columns and copies an existing row whole, so it keeps working and
-- keeps a value a newer pod wrote.
ALTER TABLE loom.code_repos
    ADD COLUMN IF NOT EXISTS `org_readable` UInt8 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `git_dir` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `scip_checkout_dir` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `git_extra_branches` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `git_fetch_pr_heads` UInt8 DEFAULT 1,
    ADD COLUMN IF NOT EXISTS `trunk` UInt8 DEFAULT 0;
